#!/bin/sh
set -eu
cd "${APP_DIR:-/app}"
python3 - <<'PY'
from pathlib import Path
Path('drift_report.py').write_text(r'''#!/usr/bin/env python3
import argparse
import json
import math
import os
import tempfile


class ValidationError(Exception):
    pass


def is_number(value):
    return type(value) in (int, float)


def is_finite_number(value):
    if type(value) is int:
        return True
    return math.isfinite(value)


def read_records(path, label):
    records = []
    dimension = None
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            for lineno, line in enumerate(handle, 1):
                if not line.strip():
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValidationError(f'{label}:{lineno}: malformed JSON') from exc
                if not isinstance(obj, dict):
                    raise ValidationError(f'{label}:{lineno}: record must be an object')
                for field in ('topic', 'snapshot', 'embedding'):
                    if field not in obj:
                        raise ValidationError(f'{label}:{lineno}: missing {field}')
                topic = obj['topic']
                snapshot = obj['snapshot']
                embedding = obj['embedding']
                if not isinstance(topic, str) or not topic:
                    raise ValidationError(f'{label}:{lineno}: topic must be non-empty string')
                if type(snapshot) is not int or snapshot < 0:
                    raise ValidationError(f'{label}:{lineno}: invalid snapshot')
                if not isinstance(embedding, list) or not embedding:
                    raise ValidationError(f'{label}:{lineno}: embedding must be non-empty array')
                for value in embedding:
                    if not is_number(value) or not is_finite_number(value):
                        raise ValidationError(f'{label}:{lineno}: embedding contains invalid number')
                if dimension is None:
                    dimension = len(embedding)
                elif len(embedding) != dimension:
                    raise ValidationError(f'{label}:{lineno}: inconsistent embedding dimensions')
                records.append((topic, snapshot, tuple(embedding)))
    except UnicodeDecodeError as exc:
        raise ValidationError(f'{label}: invalid UTF-8') from exc
    except OSError as exc:
        raise ValidationError(f'{label}: cannot read file') from exc
    if not records:
        raise ValidationError(f'{label}: empty data file')
    return records, dimension


def read_config(path):
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            try:
                config = json.load(handle)
            except json.JSONDecodeError as exc:
                raise ValidationError('config: malformed JSON') from exc
    except UnicodeDecodeError as exc:
        raise ValidationError('config: invalid UTF-8') from exc
    except OSError as exc:
        raise ValidationError('config: cannot read file') from exc
    if not isinstance(config, dict):
        raise ValidationError('config: must be an object')
    if 'reference_window' not in config or 'alert_threshold' not in config:
        raise ValidationError('config: missing required field')
    window = config['reference_window']
    threshold = config['alert_threshold']
    if type(window) is not int or window <= 0:
        raise ValidationError('config: reference_window must be a positive integer')
    if not is_number(threshold) or not is_finite_number(threshold) or threshold < 0:
        raise ValidationError('config: alert_threshold must be finite and non-negative')
    return window, threshold


def gaussian_kernel(first, second):
    distance_squared = 0.0
    for left, right in zip(first, second):
        if left == right:
            continue
        try:
            difference = left - right
        except (OverflowError, TypeError):
            return 0.0
        if type(difference) is int:
            try:
                difference = float(difference)
            except OverflowError:
                return 0.0
        elif not math.isfinite(difference):
            return 0.0
        distance_squared += difference * difference
        if not math.isfinite(distance_squared):
            return 0.0
    return math.exp(-distance_squared)


def mean_kernel(left_values, right_values):
    total = 0.0
    for left in left_values:
        for right in right_values:
            total += gaussian_kernel(left, right)
    return total / (len(left_values) * len(right_values))


def output_matches_input(output_path, input_path):
    if os.path.abspath(output_path) == os.path.abspath(input_path):
        return True
    try:
        return os.path.exists(output_path) and os.path.exists(input_path) and os.path.samefile(output_path, input_path)
    except OSError:
        return False


def write_report(path, report):
    output_path = os.path.abspath(path)
    output_dir = os.path.dirname(output_path) or '.'
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=output_dir, prefix='.drift-report-', suffix='.tmp', delete=False) as handle:
            temporary_name = handle.name
            json.dump(report, handle, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
            handle.write('\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, output_path)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass


def build_report(reference_path, current_path, config_path, output_path):
    for input_path in (reference_path, current_path, config_path):
        if output_matches_input(output_path, input_path):
            raise ValidationError('output must not replace an input file')
    reference, reference_dimension = read_records(reference_path, 'reference')
    current, current_dimension = read_records(current_path, 'current')
    if reference_dimension != current_dimension:
        raise ValidationError('reference and current embeddings have inconsistent dimensions')
    window, threshold = read_config(config_path)

    snapshots = sorted({record[1] for record in reference})
    selected_snapshots = snapshots[-window:]
    selected_set = set(selected_snapshots)
    filtered_reference = [record for record in reference if record[1] in selected_set]

    reference_by_topic = {}
    current_by_topic = {}
    for topic, snapshot, embedding in filtered_reference:
        reference_by_topic.setdefault(topic, []).append(embedding)
    for topic, snapshot, embedding in current:
        current_by_topic.setdefault(topic, []).append(embedding)

    topics = []
    for topic in sorted(set(reference_by_topic) | set(current_by_topic)):
        reference_values = reference_by_topic.get(topic, [])
        current_values = current_by_topic.get(topic, [])
        if reference_values and current_values:
            reference_mean = mean_kernel(reference_values, reference_values)
            current_mean = mean_kernel(current_values, current_values)
            cross_mean = mean_kernel(reference_values, current_values)
            mmd_squared = reference_mean + current_mean - 2.0 * cross_mean
            if mmd_squared < 0.0 or mmd_squared == 0.0:
                mmd_squared = 0.0
            threshold_breached = mmd_squared >= threshold
            status = 'drift' if threshold_breached else 'stable'
        else:
            mmd_squared = None
            threshold_breached = None
            status = 'insufficient_data'
        topics.append({
            'topic': topic,
            'reference_count': len(reference_values),
            'current_count': len(current_values),
            'mmd_squared': mmd_squared,
            'threshold_breached': threshold_breached,
            'status': status,
        })

    report = {
        'reference_window': window,
        'alert_threshold': threshold,
        'selected_reference_snapshots': selected_snapshots,
        'topics': topics,
    }
    write_report(output_path, report)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--reference', required=True)
    parser.add_argument('--current', required=True)
    parser.add_argument('--config', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    try:
        build_report(args.reference, args.current, args.config, args.output)
    except ValidationError as exc:
        print(f'error: {exc}', file=os.sys.stderr)
        return 1
    except OSError as exc:
        print(f'error: cannot write report: {exc}', file=os.sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
''', encoding='utf-8')
PY
python3 drift_report.py --reference reference.jsonl --current current.jsonl --config config.json --output report.json
