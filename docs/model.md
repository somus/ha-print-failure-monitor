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

## License

The weights are released under the repository's MIT license. They were trained on the datasets above,
whose authors are credited in the table; the SKZ dataset is CC BY-SA 4.0.
