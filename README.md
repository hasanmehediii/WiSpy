# WiSpy — Wi-Fi CSI person-presence detection

WiSpy evaluates whether ESP32 Wi-Fi measurements can detect occupancy in one room. The primary task predicts `empty` or `occupied`. The secondary task predicts the original `empty`, `present` (relatively stationary), or `moving` label.

[WiSpy Capture Station](app/README.md) runs locally and provides ESP32 firmware uploads, live CSI monitoring, activity labeling, dataset exports, and activity-model training. The results below describe the original dataset and notebook.

## Results

The first full recording supplied 131 development windows. After selecting models on that session, the notebook evaluated them on 132 three-second windows from the next full recording. Both recordings came from Room 1.

| Task | Model | Accuracy | Balanced accuracy | Macro F1 |
| --- | --- | ---: | ---: | ---: |
| Occupancy | **RSSI logistic regression (selected)** | **91.7%** | **88.3%** | **0.903** |
| Occupancy | CSI profile + dynamics SVM | 65.2% | 53.0% | 0.479 |
| Occupancy | Majority baseline | 64.4% | 50.0% | 0.392 |
| Three states | **CSI + RSSI gradient boosting (selected)** | 36.4% | 37.0% | 0.332 |
| Three states | CSI dynamics SVM | 33.3% | 33.9% | 0.321 |
| Three states | RSSI logistic regression | 41.7% | 42.0% | 0.389 |
| Three states | Majority baseline | 35.6% | 33.3% | 0.175 |

The occupancy model identified all 85 occupied windows and correctly classified 36 of 47 empty windows, with 11 false alarms. In the separate empty-only recording it raised 3 false alarms in 4 windows. The selected three-state model identified 8 of 42 stationary-present windows and classified 34 of them as moving. These results describe labeled windows from one room and closely spaced recordings.

![Held-out confusion matrices and occupancy predictions over time](output/csi_results.png)

## Algorithm selection

The notebook reads the cleaned CSV directly from the ZIP in `data/`. It converts CSI I/Q pairs to magnitude and extracts frequency-band profiles and packet-to-packet variation. The RSSI features summarize signal strength and its variability. Models receive only signal features. The benchmark uses non-overlapping three-second windows with at least 12 packets and one reliable label throughout the window.

The development recording contains three capture rounds. The notebook holds out one whole round at a time and ranks the candidates by mean macro F1, giving each class equal weight. It then refits the selected models on the 131 development windows. The 132-window test session is held out during selection and fitting.

| Candidate | Occupancy validation macro F1 | Three-state validation macro F1 |
| --- | ---: | ---: |
| Majority baseline | 0.391 | 0.175 |
| RSSI logistic regression | **0.611** | 0.406 |
| CSI dynamics SVM | 0.483 | 0.465 |
| CSI dynamics + RSSI SVM | 0.465 | 0.454 |
| CSI profile + dynamics SVM | 0.484 | 0.416 |
| CSI + RSSI SVM | 0.428 | 0.382 |
| CSI + RSSI Extra Trees | 0.515 | 0.444 |
| CSI + RSSI gradient boosting | 0.516 | **0.489** |

## Reproduce the run

Install the package versions used for the saved results, then open [the executed notebook](code/wifi_csi_presence.ipynb) in Jupyter or VS Code and run all cells. The notebook supports kernels started from the repository root or `code/` and writes its artifacts to `output/`.

```sh
python -m pip install numpy==2.5.3 pandas==3.0.6 matplotlib==3.11.2 scikit-learn==1.9.1 joblib==1.6.0 ipykernel
```

| Artifact | Contents |
| --- | --- |
| [Report PDF](docs/csi_presence_report.pdf) · [LaTeX source](docs/csi_presence_report.tex) | Dataset, evaluation protocol, model selection, results, and limitations |
| [Results figure](output/csi_results.png) | Held-out confusion matrices and occupancy timeline |
| [Metrics JSON](output/csi_metrics.json) | Validation folds, held-out scores, confusion matrices, and package versions |
| [Predictions CSV](output/csi_predictions.csv) | Ground truth and selected-model predictions for the held-out and empty-only windows |
| [Model bundle](output/csi_models.joblib) | Both fitted pipelines and their feature names |

To build the LaTeX report locally with `latexmk`, run this from the repository root. The source uses the figure in `output/`.

```sh
latexmk -cd -pdf docs/csi_presence_report.tex
```
