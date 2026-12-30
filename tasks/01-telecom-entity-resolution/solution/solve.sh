#!/bin/sh
set -eu
cd "${APP_DIR:-/app}"
cat > entity_resolver.py <<'PY'
#!/usr/bin/env python3
import argparse
import csv
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path


def jdump(value, pretty=False):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=((',', ':') if not pretty else None), indent=(2 if pretty else None))


def norm_stable(raw, kind):
    s = raw.strip()
    if s == '':
        return None, None
    s = s.replace(' ', '').replace('-', '')
    if kind == 'line_number' and s.startswith('+'):
        s = s[1:]
    if not s or any(ch < '0' or ch > '9' for ch in s):
        return None, s
    return s, None


def norm_pseudonym(raw):
    s = raw.strip()
    if s == '':
        return None, None
    return s.casefold(), None


def row_key(row):
    return (row['snapshot_id'], row['row_id'])


def ref(row):
    return row['snapshot_id'] + '/' + row['row_id']


def canonical_metadata(row):
    return jdump(row['metadata'])


def parse_inputs(input_dir):
    root = Path(input_dir)
    if not root.is_dir():
        raise ValueError('input directory does not exist or is not a directory')
    paths = sorted((p for p in root.iterdir() if p.is_file() and p.name.endswith('.csv')), key=lambda p: p.name)
    seen_stems = set()
    rows = []
    for path in paths:
        snapshot_id = path.name[:-4]
        if snapshot_id in seen_stems:
            raise ValueError('duplicate snapshot stem: ' + snapshot_id)
        seen_stems.add(snapshot_id)
        try:
            with path.open('r', encoding='utf-8', newline='') as fh:
                reader = csv.reader(fh, strict=True)
                try:
                    header = next(reader)
                except StopIteration:
                    raise ValueError('empty CSV: ' + path.name)
                if len(header) != len(set(header)) or any(h == '' for h in header):
                    raise ValueError('invalid or duplicate CSV header: ' + path.name)
                required = ['row_id', 'imsi', 'pseudonym', 'line_number']
                missing = [h for h in required if h not in header]
                if missing:
                    raise ValueError('missing required columns in ' + path.name + ': ' + ','.join(missing))
                positions = {h: header.index(h) for h in required}
                metadata_names = [h for h in header if h not in required]
                seen_ids = set()
                for line_no, values in enumerate(reader, start=2):
                    if len(values) != len(header):
                        raise ValueError('wrong field count in ' + path.name + ' at CSV line ' + str(line_no))
                    row_id = values[positions['row_id']].strip()
                    if not row_id:
                        raise ValueError('empty row_id in ' + path.name + ' at CSV line ' + str(line_no))
                    if row_id in seen_ids:
                        raise ValueError('duplicate row_id in ' + path.name + ': ' + row_id)
                    seen_ids.add(row_id)
                    imsi, imsi_invalid = norm_stable(values[positions['imsi']], 'imsi')
                    line_number, line_invalid = norm_stable(values[positions['line_number']], 'line_number')
                    pseudonym, pseudonym_invalid = norm_pseudonym(values[positions['pseudonym']])
                    invalid = {}
                    if imsi_invalid is not None:
                        invalid['imsi'] = imsi_invalid
                    if line_invalid is not None:
                        invalid['line_number'] = line_invalid
                    if pseudonym_invalid is not None:
                        invalid['pseudonym'] = pseudonym_invalid
                    metadata = {name: values[header.index(name)].strip() for name in metadata_names}
                    rows.append({
                        'snapshot_id': snapshot_id,
                        'row_id': row_id,
                        'imsi': imsi,
                        'line_number': line_number,
                        'pseudonym': pseudonym,
                        'invalid': invalid,
                        'metadata': metadata,
                        'metadata_sig': canonical_metadata({'metadata': metadata}),
                        'input_index': len(rows),
                        'csv_line': line_no,
                    })
        except UnicodeError as exc:
            raise ValueError('invalid UTF-8 in ' + path.name) from exc
        except csv.Error as exc:
            raise ValueError('invalid CSV in ' + path.name + ': ' + str(exc)) from exc
    return rows


def resolve(rows):
    n = len(rows)
    parent = list(range(n))
    rank = [0] * n

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a, b):
        a, b = find(a), find(b)
        if a == b:
            return
        if rank[a] < rank[b]:
            a, b = b, a
        parent[b] = a
        if rank[a] == rank[b]:
            rank[a] += 1

    stable_groups = {}
    for i, row in enumerate(rows):
        for field in ('imsi', 'line_number'):
            value = row[field]
            if value is not None:
                stable_groups.setdefault((field, value), []).append(i)
    for indices in stable_groups.values():
        first = indices[0]
        for i in indices[1:]:
            union(first, i)

    components = {}
    for i, row in enumerate(rows):
        if row['imsi'] is not None or row['line_number'] is not None:
            components.setdefault(find(i), []).append(i)

    raw_conflicts = []
    raw_seen = set()

    def add_conflict(reason, indices, evidence):
        indices = sorted(set(indices), key=lambda i: row_key(rows[i]))
        row_refs = [ref(rows[i]) for i in indices]
        evidence = sorted(evidence, key=lambda e: (e['field'], e['value'], tuple(e['row_refs'])))
        marker = jdump({'reason': reason, 'row_refs': row_refs, 'evidence': evidence})
        if marker in raw_seen:
            return
        raw_seen.add(marker)
        raw_conflicts.append({'reason': reason, 'indices': indices, 'row_refs': row_refs, 'evidence': evidence})

    for i, row in enumerate(rows):
        if row['invalid']:
            evidence = [
                {'field': field, 'value': value, 'row_refs': [ref(row)]}
                for field, value in sorted(row['invalid'].items())
            ]
            add_conflict('invalid_identifier', [i], evidence)
        elif row['imsi'] is None and row['line_number'] is None:
            add_conflict('missing_stable_identifier', [i], [
                {'field': 'imsi', 'value': '', 'row_refs': [ref(row)]},
                {'field': 'line_number', 'value': '', 'row_refs': [ref(row)]},
            ])

    resolved_roots = set()
    component_values = {}
    for root, indices in components.items():
        imsis = sorted({rows[i]['imsi'] for i in indices if rows[i]['imsi'] is not None})
        lines = sorted({rows[i]['line_number'] for i in indices if rows[i]['line_number'] is not None})
        component_values[root] = (imsis, lines)
        if len(imsis) > 1 or len(lines) > 1:
            evidence = []
            for field, values in (('imsi', imsis), ('line_number', lines)):
                if len(values) > 1:
                    for value in values:
                        evidence.append({
                            'field': field,
                            'value': value,
                            'row_refs': sorted(ref(rows[i]) for i in indices if rows[i][field] == value),
                        })
            add_conflict('conflicting_stable_identifiers', indices, evidence)
        else:
            if any(not rows[i]['invalid'] for i in indices):
                resolved_roots.add(root)

    for (field, value), indices in sorted(stable_groups.items(), key=lambda item: item[0]):
        metadata_groups = {}
        for i in indices:
            metadata_groups.setdefault(rows[i]['metadata_sig'], []).append(i)
        if len(metadata_groups) > 1:
            evidence = []
            for metadata_sig, group in sorted(metadata_groups.items()):
                evidence.append({
                    'field': 'metadata',
                    'value': metadata_sig,
                    'row_refs': sorted(ref(rows[i]) for i in group),
                })
            add_conflict('conflicting_metadata', indices, evidence)

    pseudonym_components = {}
    for root in resolved_roots:
        for i in components[root]:
            value = rows[i]['pseudonym']
            if value is not None:
                pseudonym_components.setdefault(value, set()).add(root)
    ambiguous_pseudonyms = set()
    for value, roots in sorted(pseudonym_components.items()):
        if len(roots) > 1:
            ambiguous_pseudonyms.add(value)
            affected = [i for i, row in enumerate(rows) if row['pseudonym'] == value]
            add_conflict('ambiguous_pseudonym', affected, [{
                'field': 'pseudonym',
                'value': value,
                'row_refs': sorted(ref(rows[i]) for i in affected),
            }])

    entity_for_row = {}
    entity_components = {}
    for root in sorted(resolved_roots):
        indices = components[root]
        imsis, lines = component_values[root]
        imsi_value = imsis[0] if imsis else ''
        line_value = lines[0] if lines else ''
        entity_id = 'ent_' + hashlib.sha256(
            ('imsi=' + imsi_value + '\nline_number=' + line_value).encode('utf-8')
        ).hexdigest()[:16]
        assigned = [i for i in indices if not rows[i]['invalid']]
        if not assigned:
            continue
        entity_components[entity_id] = {'indices': assigned, 'imsis': imsis, 'lines': lines}
        for i in assigned:
            entity_for_row[i] = entity_id

    conflict_records = []
    for record in raw_conflicts:
        conflict_records.append({
            'reason': record['reason'],
            'row_refs': record['row_refs'],
            'evidence': record['evidence'],
            'indices': record['indices'],
        })
    conflict_records.sort(key=lambda c: jdump({
        'reason': c['reason'], 'row_refs': c['row_refs'], 'evidence': c['evidence']
    }))
    row_conflicts = {i: [] for i in range(n)}
    for number, record in enumerate(conflict_records, start=1):
        conflict_id = 'C%06d' % number
        record['conflict_id'] = conflict_id
        for i in record['indices']:
            row_conflicts[i].append(conflict_id)

    classifications = {}
    seen_duplicates = {}
    for i, row in enumerate(rows):
        if i not in entity_for_row:
            classifications[i] = 'unresolved'
            continue
        signature = jdump({
            'imsi': row['imsi'] or '',
            'line_number': row['line_number'] or '',
            'pseudonym': row['pseudonym'] or '',
            'metadata': row['metadata'],
        })
        duplicate_key = (row['snapshot_id'], signature)
        if duplicate_key in seen_duplicates:
            classifications[i] = 'duplicate'
        else:
            seen_duplicates[duplicate_key] = i
            classifications[i] = 'linked'

    entities = []
    for entity_id, info in entity_components.items():
        pseudonyms = sorted({rows[i]['pseudonym'] for i in info['indices'] if rows[i]['pseudonym'] is not None})
        entities.append({
            'entity_id': entity_id,
            'member_count': len(info['indices']),
            'stable_imsis': info['imsis'],
            'stable_line_numbers': info['lines'],
            'pseudonyms': pseudonyms,
        })
    entities.sort(key=lambda e: e['entity_id'])

    def audit_evidence(i):
        row = rows[i]
        result = []
        if i in entity_for_row:
            root = find(i)
            component_indices = components[root]
            for field in ('imsi', 'line_number'):
                value = row[field]
                if value is not None:
                    result.append({
                        'field': field,
                        'value': value,
                        'row_refs': sorted(ref(rows[j]) for j in component_indices if rows[j][field] == value),
                    })
            if row['pseudonym'] is not None and row['pseudonym'] not in ambiguous_pseudonyms:
                result.append({
                    'field': 'pseudonym',
                    'value': row['pseudonym'],
                    'row_refs': sorted(ref(rows[j]) for j in range(n) if rows[j]['pseudonym'] == row['pseudonym']),
                })
        for conflict_id in sorted(row_conflicts[i], key=lambda x: int(x[1:])):
            record = next(c for c in conflict_records if c['conflict_id'] == conflict_id)
            result.append({
                'conflict_id': conflict_id,
                'reason': record['reason'],
                'evidence': record['evidence'],
            })
        return result

    audit_rows = []
    for i, row in enumerate(rows):
        audit_rows.append({
            'snapshot_id': row['snapshot_id'],
            'row_id': row['row_id'],
            'classification': classifications[i],
            'entity_id': entity_for_row.get(i, ''),
            'conflict_ids': sorted(row_conflicts[i], key=lambda x: int(x[1:])),
            'imsi_normalized': row['imsi'] if row['imsi'] is not None else (row['invalid'].get('imsi', '') if 'imsi' in row['invalid'] else ''),
            'line_number_normalized': row['line_number'] if row['line_number'] is not None else (row['invalid'].get('line_number', '') if 'line_number' in row['invalid'] else ''),
            'pseudonym_normalized': row['pseudonym'] if row['pseudonym'] is not None else (row['invalid'].get('pseudonym', '') if 'pseudonym' in row['invalid'] else ''),
            'metadata_json': jdump(row['metadata']),
            'evidence_json': jdump(audit_evidence(i)),
        })
    audit_rows.sort(key=lambda r: (r['snapshot_id'], r['row_id']))
    return entities, audit_rows, conflict_records


def csv_text(headers, records):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, lineterminator='\n')
    writer.writerow(headers)
    for record in records:
        writer.writerow(record)
    return stream.getvalue().encode('utf-8')


def publish(output_dir, contents):
    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    targets = [out / name for name in ('entities.csv', 'row_audit.csv', 'conflicts.json')]
    for target in targets:
        if target.exists() and target.is_dir() and not target.is_symlink():
            raise OSError('output target is a directory: ' + str(target))
    temp_paths = []
    backup_paths = {}
    installed = []
    try:
        for target, data in zip(targets, contents):
            fd, name = tempfile.mkstemp(prefix='.entity-resolver-', dir=str(out))
            temp_paths.append(Path(name))
            try:
                with os.fdopen(fd, 'wb') as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise
        for target in targets:
            if os.path.lexists(target):
                fd, backup_name = tempfile.mkstemp(prefix='.entity-resolver-backup-', dir=str(out))
                os.close(fd)
                backup = Path(backup_name)
                backup.unlink()
                os.replace(target, backup)
                backup_paths[target] = backup
        for target, temporary in zip(targets, temp_paths):
            os.replace(temporary, target)
            installed.append(target)
        temp_paths = []
    except Exception:
        for target in installed:
            try:
                target.unlink()
            except OSError:
                pass
        for target, backup in backup_paths.items():
            try:
                if os.path.lexists(target):
                    if target.is_dir() and not target.is_symlink():
                        shutil.rmtree(target)
                    else:
                        target.unlink()
                os.replace(backup, target)
            except OSError:
                pass
        for temporary in temp_paths:
            try:
                temporary.unlink()
            except OSError:
                pass
        for backup in backup_paths.values():
            try:
                backup.unlink()
            except OSError:
                pass
        raise
    else:
        for backup in backup_paths.values():
            try:
                backup.unlink()
            except OSError:
                pass


def main(argv=None):
    parser = argparse.ArgumentParser(description='Offline deterministic entity resolver')
    parser.add_argument('--input-dir', required=True)
    parser.add_argument('--output-dir', required=True)
    args = parser.parse_args(argv)
    try:
        rows = parse_inputs(args.input_dir)
        entities, audits, conflicts = resolve(rows)
        entity_bytes = csv_text(
            ['entity_id', 'member_count', 'stable_imsis', 'stable_line_numbers', 'pseudonyms'],
            [[e['entity_id'], str(e['member_count']), jdump(e['stable_imsis']), jdump(e['stable_line_numbers']), jdump(e['pseudonyms'])] for e in entities],
        )
        audit_bytes = csv_text(
            ['snapshot_id', 'row_id', 'classification', 'entity_id', 'conflict_ids', 'imsi_normalized', 'line_number_normalized', 'pseudonym_normalized', 'metadata_json', 'evidence_json'],
            [[a['snapshot_id'], a['row_id'], a['classification'], a['entity_id'], jdump(a['conflict_ids']), a['imsi_normalized'], a['line_number_normalized'], a['pseudonym_normalized'], a['metadata_json'], a['evidence_json']] for a in audits],
        )
        conflict_json = {
            'schema_version': '1',
            'row_count': len(rows),
            'conflict_count': len(conflicts),
            'conflicts': [
                {'conflict_id': c['conflict_id'], 'reason': c['reason'], 'row_refs': c['row_refs'], 'evidence': c['evidence']}
                for c in conflicts
            ],
        }
        conflict_bytes = (jdump(conflict_json, pretty=True) + '\n').encode('utf-8')
        publish(args.output_dir, [entity_bytes, audit_bytes, conflict_bytes])
        return 0
    except Exception as exc:
        sys.stderr.write('error: ' + str(exc) + '\n')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
PY
chmod 755 entity_resolver.py
python3 -m py_compile entity_resolver.py
