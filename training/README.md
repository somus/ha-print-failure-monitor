# Training the on-device model

These scripts rebuild `custom_components/print_failure_monitor/model/convnext_atto.npz`, the model
behind [Early checks](../docs/tuning.md#early-checks). [docs/model.md](../docs/model.md) describes the
model and its evaluation.

## Setup

Python 3.13, then:

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
```

Training ran on an Apple M1 Pro (MPS) in about 40 minutes. Elsewhere it falls back to the CPU, which is
much slower.

## Datasets

Download each dataset from the links in [docs/model.md](../docs/model.md#how-it-was-trained) into one
root folder with this layout:

| Path under the root | Dataset |
|---|---|
| `hf/bambu/` (`tl_meta.csv` and the videos) | Bambu timelapse dataset |
| `hf/skz/` (`images/`, `labels/`) | SKZ Errors_Additive_Manufacturing_Plattform_Cam |
| `rfdl/projelerim_v3/` (COCO export, `train/`, `valid/`, `test/`) | Spagheti + Sticking + Warping 2, version 3 |
| `kaggle/chekhov1337-.../timelapse/` | 3D printing defects (chekhov1337) |
| `kaggle/hu/FDM-3D-Printing-Defect-Dataset/data/` | FDM 3D printing defect dataset (Hu et al.) |
| `ft3d/FT3D_Dataset/dataset/` | FT3D |
| `hf/3dcli/` (`labels.jsonl` and frames) | 3d-cli print failure frames |

## Steps

1. Build the frames and manifest (splits are by printer and by print, never by frame):

   ```sh
   .venv/bin/python -I build_manifest.py <root>
   ```

2. Label every row with the decision model, using the integration's own questions. Needs a Google AI
   API key in a file. The free tier allows about 26 frames a minute and 10,000 a day, so the full set
   takes two days; the script resumes where it stopped.

   ```sh
   ./run_teacher.sh <root> <key file>
   ```

3. Train (writes `runs/convnext_atto.d2_in1k/`):

   ```sh
   .venv/bin/python -I train.py <root> convnext_atto.d2_in1k --epochs 10
   ```

4. Export the weights and check the numpy model against PyTorch:

   ```sh
   .venv/bin/python export_numpy.py runs/convnext_atto.d2_in1k \
     ../custom_components/print_failure_monitor/model/convnext_atto.npz
   .venv/bin/python -I parity.py <root> runs/convnext_atto.d2_in1k
   ```

5. Add the anchor set, the training frames (half of them failures) that every on-device refit mixes in:

   ```sh
   .venv/bin/python anchors.py <root> runs/convnext_atto.d2_in1k \
     ../custom_components/print_failure_monitor/model/convnext_atto.npz
   ```

The decision model's answers vary slightly between runs, so a retrained model won't match the shipped
weights bit for bit.
