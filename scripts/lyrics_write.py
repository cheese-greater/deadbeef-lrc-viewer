#!/usr/bin/env python3
"""Write .lrc files next to tracks from the lookup results.

Only results with status "found" get a file. An existing .lrc is only replaced when this
script wrote it and it is unchanged since (its checksum matches the written list), for
example when a later lookup found synced lyrics where there were only plain ones.
Every file written is recorded in the written list, so verified lyrics can always be
told apart from anything added another way.

  --dry-run          count what would be written, change nothing
  --review N         print N random matches (our tags against LRCLIB's) for spot-checking
  --output-root DIR  write the .lrc files under DIR instead of next to the tracks

The exclusions file (default ~/.local/share/music-lyrics/no-lyrics.txt) lists, one per line,
either a top-level artist folder (no lyrics for anything in it, except tracks with "vocal"
in the title) or a track path relative to the library (no lyrics for that track). Lines
starting with # are comments. Use it for wrong lyrics that pass every automatic check,
such as instrumental jazz that LRCLIB has junk records for.
"""

import argparse
import hashlib
import json
import os
import random
import re
import sys

INSTRUMENTAL_PATTERN = re.compile(r'instrumental|karaoke|off[ -]?vocal|backing track', re.IGNORECASE)
VOCALS_ONLY_PATTERN = re.compile(r'a ?c+ap+el+a', re.IGNORECASE)


def load_results(results_path):
    latest = {}
    with open(results_path, encoding='utf-8') as results_file:
        for line in results_file:
            if line.strip():
                entry = json.loads(line)
                latest[entry['path']] = entry
    return latest


def is_instrumental_release(entry):
    """Instrumental or karaoke versions get no lyrics, even when LRCLIB has a record for them.
    A cappella tracks are vocals only, so they keep theirs, even on an instrumentals album."""
    if INSTRUMENTAL_PATTERN.search(entry['title']):
        return True
    return bool(INSTRUMENTAL_PATTERN.search(entry['album'])) and not VOCALS_ONLY_PATTERN.search(entry['title'])


def existing_is_synced(lyrics_path):
    with open(lyrics_path, encoding='utf-8', errors='replace') as lyrics_file:
        return any(re.match(r'\s*\[\d+:\d', line) for line in lyrics_file)


def load_exclusions(exclusions_path):
    artist_folders, track_paths = set(), set()
    if os.path.exists(exclusions_path):
        with open(exclusions_path, encoding='utf-8') as exclusions_file:
            for line in exclusions_file:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                (track_paths if '/' in line else artist_folders).add(line)
    return artist_folders, track_paths


def is_excluded(entry, artist_folders, track_paths):
    if entry['path'] in track_paths:
        return True
    return entry['path'].split('/')[0] in artist_folders and not re.search(r'vocal', entry['title'], re.IGNORECASE)


def lyrics_path_for(root, relative_audio_path):
    stem, _extension = os.path.splitext(relative_audio_path)
    return os.path.join(root, stem + '.lrc')


def review(found_entries, sample_size):
    random.seed()
    for entry in random.sample(found_entries, min(sample_size, len(found_entries))):
        matched = entry['lrclib']
        first_lines = [line for line in entry['lyrics'].splitlines() if line.strip()][:2]
        print(f"{entry['path']}\n"
              f"  ours:   {' / '.join(entry['artists'])} | {entry['title']} | {entry['album']} | {entry['duration']:.1f}s\n"
              f"  lrclib: {matched['artist']} | {matched['title']} | {matched['album']} | {matched['duration']}s"
              f"  [{entry['kind']}, via {entry['via']}{', ' + entry['note'] if entry.get('note') else ''}]\n"
              + ''.join(f'    {line}\n' for line in first_lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--library', default='/mnt/media/music')
    parser.add_argument('--results', default=os.path.expanduser('~/.local/share/music-lyrics/results.jsonl'))
    parser.add_argument('--written', default=os.path.expanduser('~/.local/share/music-lyrics/written.jsonl'))
    parser.add_argument('--output-root', help='write under this folder instead of the library')
    parser.add_argument('--exclusions', default=os.path.expanduser('~/.local/share/music-lyrics/no-lyrics.txt'))
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--review', type=int, default=0)
    arguments = parser.parse_args()

    os.makedirs(os.path.dirname(os.path.abspath(arguments.written)), exist_ok=True)
    results = load_results(arguments.results)
    status_counts = {}
    for entry in results.values():
        label = entry['status'] + (f":{entry['kind']}" if entry.get('kind') else '')
        status_counts[label] = status_counts.get(label, 0) + 1
    print('results: ' + ', '.join(f'{key} {value}' for key, value in sorted(status_counts.items())))

    found_entries = [entry for entry in results.values() if entry['status'] == 'found']
    instrumental_release_count = sum(1 for entry in found_entries if is_instrumental_release(entry))
    found_entries = [entry for entry in found_entries if not is_instrumental_release(entry)]
    print(f'skipped as instrumental or karaoke releases: {instrumental_release_count}')
    artist_folders, track_paths = load_exclusions(arguments.exclusions)
    excluded_count = sum(1 for entry in found_entries if is_excluded(entry, artist_folders, track_paths))
    found_entries = [entry for entry in found_entries if not is_excluded(entry, artist_folders, track_paths)]
    print(f'skipped by the exclusions file: {excluded_count}')
    if arguments.review:
        review(found_entries, arguments.review)
        return 0

    output_root = arguments.output_root or arguments.library
    written_checksums = {}
    if os.path.exists(arguments.written):
        with open(arguments.written, encoding='utf-8') as existing_written_file:
            for line in existing_written_file:
                if line.strip():
                    written_entry = json.loads(line)
                    written_checksums[written_entry['path']] = written_entry['sha256']
    write_counts = {'written': 0, 'updated': 0, 'unchanged': 0, 'kept synced over plain': 0, 'already has .lrc': 0,
                    'track missing': 0}
    written_file = None if arguments.dry_run else open(arguments.written, 'a', encoding='utf-8')
    for entry in sorted(found_entries, key=lambda entry: entry['path']):
        if not os.path.exists(os.path.join(arguments.library, entry['path'])):
            write_counts['track missing'] += 1
            continue
        target_path = lyrics_path_for(output_root, entry['path'])
        new_checksum = hashlib.sha256(entry['lyrics'].encode('utf-8')).hexdigest()
        if os.path.exists(target_path):
            with open(target_path, 'rb') as existing_file:
                existing_checksum = hashlib.sha256(existing_file.read()).hexdigest()
            if existing_checksum != written_checksums.get(os.path.relpath(target_path, output_root)):
                write_counts['already has .lrc'] += 1
                continue
            if existing_checksum == new_checksum:
                write_counts['unchanged'] += 1
                continue
            if entry['kind'] == 'plain' and existing_is_synced(target_path):
                write_counts['kept synced over plain'] += 1
                continue
            write_counts['updated'] += 1
        else:
            write_counts['written'] += 1
        if arguments.dry_run:
            continue
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        temporary_path = target_path + '.partial'
        with open(temporary_path, 'w', encoding='utf-8', newline='\n') as lyrics_file:
            lyrics_file.write(entry['lyrics'])
        os.replace(temporary_path, target_path)
        written_file.write(json.dumps({
            'path': os.path.relpath(target_path, output_root),
            'kind': entry['kind'],
            'lrclib_id': entry['lrclib']['id'],
            'sha256': new_checksum
        }, ensure_ascii=False) + '\n')
    if written_file:
        written_file.close()
    prefix = 'would write' if arguments.dry_run else 'done'
    print(f'{prefix}: ' + ', '.join(f'{key} {value}' for key, value in write_counts.items()))
    return 0


if __name__ == '__main__':
    sys.exit(main())
