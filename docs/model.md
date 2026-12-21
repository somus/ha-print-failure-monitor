# On-device model

`custom_components/print_failure_monitor/model/convnext_atto.npz` holds the weights used by
[Early checks](tuning.md#early-checks). It runs in plain numpy (`local_model.py`), so it needs no
extra packages. The scripts that produced it are in [training/](../training/README.md).

## What it is

- Backbone: ConvNeXt-Atto (timm `convnext_atto.d2_in1k`, ImageNet-1k pretrained), 3.6 million
  parameters, stored as float16 (6 MB).
- Input: the camera frame cut to the plate area, resized to 256 x 256.
- Output: a probability for each of `plate_visible`, `spaghetti`, `detached`, `nozzle_blob` and
  `warping`. Early checks use spaghetti, detached and nozzle_blob only; the warping labels it was
  trained on were unreliable.

## How it was trained

The integration's own questions were sent to `gemini-decision-1` for every training frame, and the
model was trained to reproduce those probabilities (distillation), with one temperature per
question fitted on held-out prints.

About 16,300 frames:

| Source | Frames | License |
|---|---|---|
| [Bambu timelapse dataset](https://huggingface.co/datasets/v2thegreat/bambu-timelapse-dataset) (v2thegreat and contributors) | 5,837, including frame pairs | CC BY 4.0 |
| [SKZ Errors_Additive_Manufacturing_Plattform_Cam](https://huggingface.co/datasets/DasKunststoffZentrumSKZ/Errors_Additive_Manufacturing_Plattform_Cam) | 3,145 | CC BY-SA 4.0 |
| [Spagheti + Sticking + Warping 2](https://universe.roboflow.com/projelerim/spagheti-sticking-warping-2) (projelerim, Roboflow Universe) | 4,230 | CC BY 4.0 |
| [3D printing defects](https://www.kaggle.com/datasets/chekhov1337/3d-printing-defects-binary-classification-dataset) (chekhov1337, Kaggle) | 1,980 | MIT |
| [FDM 3D printing defect dataset](https://www.kaggle.com/datasets/wengmhu/fdm-3d-printing-defect-dataset) (Hu et al., Kaggle) | 573 | MIT |
| [FT3D](https://zenodo.org/records/20379284) (test only) | 140 | MIT |
| [3d-cli print failure frames](https://huggingface.co/datasets/Alex-Ultra/3d-cli-print-failure-frames) (test only) | 436 | CC BY 4.0 |

## How it was evaluated

Printers held out of training entirely: an Elegoo Centauri Carbon (FT3D), a Snapmaker U1 and a
Creality K1 SE (3d-cli), and one contributor's Bambu printer. Agreement with the decision model
(AUROC) on those: spaghetti 0.95, detached 0.89, nozzle_blob 0.84. On human labels, spaghetti scored
0.999.

As a trigger at 0.4, it fired on about 7% of healthy frames and 73% of failure frames on the held-out
printers. It's weakest on small failures in a low, wide view, which is why it only ever starts a
check early and never decides a failure.

## Learning on each printer

The backbone never changes on the Home Assistant machine. After each print, the three trigger outputs
(spaghetti, detached, nozzle_blob) are refit by logistic regression on that printer's checked frames,
with the decision model's answers as targets. Each refit starts from the shipped outputs, never from
the last refit. What keeps it safe:

- An anchor set of 800 training frames, half of them failures, is mixed into every refit with as much
  weight as all the printer's clean frames together.
- The printer's own failures are weighted up to 5 times their share of its frames, and never more than
  its clean frames, so a few dozen failures among thousands of clean frames still count.
- The refit is pulled toward the shipped outputs.
- Some frames are never trained on and only judge a refit: every 4th anchor failure (100 frames), and
  every 5th clean frame from a scheduled check on that printer. Checks the on-device model asked for,
  or Check now, are trained on but never held out, since they aren't a fair sample of the printer.
- A refit is kept only if, compared with the shipped outputs, each question fires on at least as many
  held-out anchor failures and local failures, and the three together fire on no more held-out clean
  frames.
- A refit that fails that check is tried again 75%, 50% and 25% of the way from the shipped outputs,
  and the largest step that passes is kept.

Without the anchor set, learning from 87 clean prints on one Bambu printer dropped the share of other
cameras' failures it fired on from 93% to 32%. With it, that stayed at 93%, and false triggers on that
printer went from 5.9% to 3.1%, with all 72 refits kept. On FT3D the full refits fired on 3 of 14
held-out clean frames that the shipped outputs didn't; a quarter step passed and caught 52 of 67
failures instead of 50. The replay is in prints' recorded order, scoring each print before learning
from it.

On a Bambu P1S's first week (40 prints, 4,058 checked frames), the same replay fired on 2.7% of clean
frames from scheduled checks in the second half of the prints, against 5.2% for the shipped outputs
and 3.7% before failures were weighted up. Weighting them 10 times their share did better on the P1S
but worse on the Bambu printer above. Training on hardened answers (yes or no, unsure left out) caught
10 of 15 failure frames, against 13 to 14 for the others.

## Possible improvements

From a review of continual-learning research and similar products, to try once there are diagnostics
from real printers, each checked with the same held-out-printer replay:

- Stop asking again within a print once the decision model called a triggered frame clean, unless the
  score rises further. On the P1S, 7 of 40 prints caused most early checks, and most were answered clean.
  Each check now records what started it and the on-device scores, to judge this on real prints.
- Build the anchor set stratified by failure type and source printer.
- Keep scoring the shipped outputs alongside the learned ones, and start over when a camera's view
  changes without its settings changing (moved or obscured camera).
- Compare against a closed-form head (shared-covariance LDA) as a baseline.

## License

The weights are released under the repository's MIT license. They were trained on the datasets above,
whose authors are credited in the table; the SKZ dataset is CC BY-SA 4.0.
