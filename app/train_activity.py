"""Fit an activity classifier and evaluate it on a held-out subject or session."""

import argparse
import csv
import io
import json
import math
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

import joblib
import numpy as np
import sklearn
from sklearn.base import clone
from sklearn.ensemble import ExtraTreesClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix, f1_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from threadpoolctl import threadpool_limits


WINDOW_SECONDS = 3.0
MIN_PACKETS = 12
FEATURE_VERSION = 1


def features(iq, rssi):
    pairs = np.asarray(iq, dtype=np.float32).reshape(len(iq), -1, 2)[:, 2:]
    magnitude = np.log1p(np.hypot(pairs[:, :, 0], pairs[:, :, 1]))
    relative = magnitude - np.median(magnitude, axis=1, keepdims=True)
    rssi = np.asarray(rssi)
    result = [rssi.mean(), rssi.std(), np.abs(np.diff(rssi)).mean()]
    for signal in (magnitude, relative):
        for band in np.array_split(signal, 8, axis=1):
            step = np.abs(np.diff(band, axis=0)).mean(axis=1)
            result.extend([np.median(band), band.std(axis=0).mean(), step.mean(), np.quantile(step, 0.9)])
    return np.asarray(result, dtype=np.float32)


class LivePredictor:
    def __init__(self, model_path):
        bundle = joblib.load(model_path)
        if bundle["feature_version"] != FEATURE_VERSION:
            raise ValueError("This activity model uses a different feature version.")
        self.bundle = bundle
        self.reset()

    def reset(self):
        self.start = None
        self.link = None
        self.packets = []

    def push(self, packet, now):
        link = (packet.receiver, packet.peer, packet.channel)
        if len(packet.iq) != self.bundle["csi_bytes"]:
            return None
        if self.link != link:
            self.reset()
            self.link = link
        if self.start is None:
            self.start = now
        duration = self.bundle["window_seconds"]
        result = None
        if now - self.start >= duration:
            if len(self.packets) >= self.bundle["minimum_packets"] and now - self.start < 2 * duration:
                vector = features([item.iq for item in self.packets], [item.rssi for item in self.packets])
                model = self.bundle["model"]
                prob = model.predict_proba(vector.reshape(1, -1))[0]
                winner = int(np.argmax(prob))
                result = {"label": str(model.classes_[winner]), "score": float(prob[winner]),
                          "packets": len(self.packets)}
            self.start += math.floor((now - self.start) / duration) * duration
            self.packets.clear()
        self.packets.append(packet)
        return result


@contextmanager
def capture_rows(path):
    if path.suffix.lower() == ".zip":
        with ZipFile(path) as archive:
            csv_members = [name for name in archive.namelist() if Path(name).suffix.lower() == ".csv"]
            clean = [name for name in csv_members if PurePosixPath(name).name.endswith("_clean.csv")]
            if len(clean or csv_members) != 1:
                raise ValueError(f"Expected one cleaned or single CSV in {path.name}.")
            with io.TextIOWrapper(archive.open((clean or csv_members)[0]), encoding="utf-8-sig") as stream:
                yield csv.DictReader(stream)
    else:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            yield csv.DictReader(stream)


def load_windows(paths, duration, min_packets, allow_demo=False):
    sessions = defaultdict(list)
    seen_sessions = set()
    sources = set()
    for path in paths:
        file_sessions = set()
        with capture_rows(path) as reader:
            required = {"pc_time", "session_id", "receiver_id", "interval_id", "label", "rssi", "csi_data"}
            if not required.issubset(reader.fieldnames or ()):
                raise ValueError(f"Missing CSI collection columns in {path.name}.")
            for row in reader:
                source = row.get("source") or "esp32"
                sources.add(source)
                if source == "simulated" and not allow_demo:
                    raise ValueError("Simulated captures require --allow-demo.")
                key = (row["session_id"], row["receiver_id"])
                if key in seen_sessions:
                    raise ValueError(f"Duplicate recording {key[0]} across input files.")
                file_sessions.add(key)
                elapsed = row.get("host_elapsed_s")
                clock = float(elapsed) if elapsed else datetime.fromisoformat(row["pc_time"]).timestamp()
                if not math.isfinite(clock):
                    raise ValueError(f"Invalid packet clock in {path.name}.")
                sessions[key].append((clock, row))
        seen_sessions.update(file_sessions)
    if len(sources) > 1:
        raise ValueError("Collect and train real and simulated data separately.")

    rows, vectors, widths = [], [], set()
    for (session, receiver), records in sessions.items():
        records.sort(key=lambda item: item[0])
        origin = 0 if records[0][1].get("host_elapsed_s") else records[0][0]
        bins = defaultdict(list)
        tail = int((records[-1][0] - origin) // duration)
        for clock, packet in records:
            slot = int((clock - origin) // duration)
            if slot < tail:
                bins[slot].append(packet)
        for slot, packets in bins.items():
            if len(packets) < min_packets:
                continue
            metadata = {(p["label"], p["interval_id"], p.get("subject_id") or "", p.get("channel"), p.get("tx_mac"))
                        for p in packets}
            if len(metadata) != 1:
                continue
            label, interval, subject, _, _ = next(iter(metadata))
            if not label or label == "unlabeled":
                continue
            width_set = set()
            iq = []
            rssi = []
            for packet in packets:
                values = json.loads(packet["csi_data"])
                if (not isinstance(values, list) or len(values) < 20 or len(values) % 2
                        or any(type(value) not in (float, int) or not math.isfinite(value) for value in values)):
                    raise ValueError(f"Invalid CSI I/Q values in session {session}.")
                signal = float(packet["rssi"])
                if not math.isfinite(signal):
                    raise ValueError(f"Invalid RSSI in session {session}.")
                width_set.add(len(values))
                iq.append(values)
                rssi.append(signal)
            if len(width_set) != 1:
                continue
            widths.update(width_set)
            rows.append({"session_id": session, "receiver_id": receiver, "subject_id": subject,
                         "interval_id": interval, "window_start_s": round(slot * duration, 6),
                         "packet_count": len(packets), "label": label})
            vectors.append(features(iq, rssi))
    if len(widths) != 1:
        raise ValueError("Use recordings with one CSI packet width and enough complete labeled windows.")
    return rows, np.stack(vectors), widths.pop(), sources.pop()


def train(paths, destination, *, group_by="auto", test_group=None, duration=WINDOW_SECONDS,
          min_packets=MIN_PACKETS, allow_demo=False):
    if not math.isfinite(duration) or duration <= 0 or min_packets < 2:
        raise ValueError("Use a finite positive window duration and at least two packets.")
    paths = sorted({file.resolve() for path in paths for file in (path.glob("*.csv") if path.is_dir() else [path])})
    if not paths:
        raise ValueError("Record and stop labeled sessions before training.")
    rows, vectors, width, source = load_windows(paths, duration, min_packets, allow_demo)
    use_subjects = group_by == "subject" or (group_by == "auto" and all(row["subject_id"] for row in rows))
    field = "subject_id" if use_subjects else "session_id"
    groups = np.asarray([row[field] for row in rows])
    if use_subjects and any(not group for group in groups):
        raise ValueError("Subject holdout requires a participant code on every recording.")
    labels = np.asarray([row["label"] for row in rows])
    classes = set(labels.tolist())
    if len(classes) < 2:
        raise ValueError("Record at least two labeled activities across independent groups.")
    group_names = sorted(set(groups.tolist()))
    candidates = [test_group] if test_group else list(reversed(group_names))

    def full_coverage(mask):
        return set(labels[mask]) == classes

    held_out = next((group for group in candidates if full_coverage(groups == group)
                     and full_coverage(groups != group)), None)
    if held_out is None:
        coverage = "; ".join(f"{group}: {', '.join(sorted(set(labels[groups == group])))}" for group in group_names)
        raise ValueError(f"Every activity needs windows in training and holdout groups ({field}). Available: {coverage}.")
    test = groups == held_out
    development = ~test
    folds = [(development & (groups != group), groups == group) for group in group_names if group != held_out
             and full_coverage(development & (groups != group)) and full_coverage(groups == group)]
    algorithms = {
        "Logistic regression": make_pipeline(StandardScaler(), LogisticRegression(class_weight="balanced", max_iter=1500)),
        "Extra Trees": ExtraTreesClassifier(n_estimators=180, min_samples_leaf=2, class_weight="balanced", random_state=42),
    }
    scores = {}
    with threadpool_limits(limits=1):
        if len(folds) >= 2:
            for name, estimator in algorithms.items():
                scores[name] = float(np.mean([
                    f1_score(labels[valid], clone(estimator).fit(vectors[fit], labels[fit]).predict(vectors[valid]),
                             average="macro", zero_division=0) for fit, valid in folds
                ]))
        selected = max(scores, key=scores.get) if scores else "Logistic regression"
        model = algorithms[selected].fit(vectors[development], labels[development])
        predicted = model.predict(vectors[test])

    ordered = sorted(classes)
    metrics = {
        "source": source, "algorithm": selected, "validation_macro_f1": scores,
        "selection": "grouped development macro F1" if scores else "logistic regression preset",
        "group_field": field, "test_group": held_out, "training_groups": [group for group in group_names if group != held_out],
        "training_windows": int(development.sum()), "test_windows": int(test.sum()), "labels": ordered,
        "training_class_counts": dict(Counter(labels[development].tolist())),
        "test_class_counts": dict(Counter(labels[test].tolist())),
        "window_seconds": duration, "minimum_packets": min_packets, "csi_bytes": width,
        "accuracy": float(accuracy_score(labels[test], predicted)),
        "balanced_accuracy": float(balanced_accuracy_score(labels[test], predicted)),
        "macro_f1": float(f1_score(labels[test], predicted, average="macro", zero_division=0)),
        "confusion_matrix": confusion_matrix(labels[test], predicted, labels=ordered).tolist(),
        "classification_report": classification_report(labels[test], predicted, labels=ordered, output_dict=True, zero_division=0),
        "scikit_learn": sklearn.__version__, "inputs": [path.name for path in paths],
    }
    destination.mkdir(parents=True, exist_ok=False)
    joblib.dump({"model": model, "feature_version": FEATURE_VERSION, "window_seconds": duration,
                 "minimum_packets": min_packets, "csi_bytes": width, "source": source,
                 "scikit_learn": sklearn.__version__}, destination / "activity_model.joblib", compress=3)
    with (destination / "activity_predictions.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=[*rows[0], "predicted"])
        writer.writeheader()
        for row, label in zip((row for row, keep in zip(rows, test) if keep), predicted):
            writer.writerow({**row, "predicted": label})
    report = destination / "activity_metrics.json"
    staged_report = report.with_suffix(".json.part")
    staged_report.write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    staged_report.replace(report)
    return metrics


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="+", type=Path, help="CSV files, directories of CSVs, or a ZIP containing one CSV")
    parser.add_argument("--out", type=Path, required=True, help="New directory for the model and test results")
    parser.add_argument("--group-by", default="auto", choices=("auto", "subject", "session"))
    parser.add_argument("--test-group", help="Explicit participant or session to hold out")
    parser.add_argument("--window-seconds", default=WINDOW_SECONDS, type=float)
    parser.add_argument("--min-packets", default=MIN_PACKETS, type=int)
    parser.add_argument("--allow-demo", action="store_true")
    args = parser.parse_args()
    start = time.monotonic()
    metrics = train(args.input, args.out, group_by=args.group_by, test_group=args.test_group,
                    duration=args.window_seconds, min_packets=args.min_packets, allow_demo=args.allow_demo)
    print(f"{metrics['algorithm']} | {metrics['test_windows']} windows | "
          f"accuracy {metrics['accuracy']:.1%} | macro F1 {metrics['macro_f1']:.3f}")
    print(f"Saved {args.out} in {time.monotonic() - start:.1f} seconds.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as error:
        raise SystemExit(str(error)) from error
