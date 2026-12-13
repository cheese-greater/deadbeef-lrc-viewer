#!/usr/bin/env python3
"""Look up lyrics on LRCLIB for every track in the music library, strictly.

Writes one JSON line per track to the results file; nothing in the library is touched.
A result is only accepted when the title matches, one of the artists matches, and the
length is within 2 seconds. Synced lyrics must have increasing timestamps that end
before the track does, otherwise the plain lyrics are kept instead.

Resumable: tracks already in the results file are skipped (except errors, which are retried).
"""

import argparse
import concurrent.futures
import json
import os
import random
import re
import struct
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

API_BASE = 'https://lrclib.net/api'
USER_AGENT = 'lyrics-lookup/1.0 (personal music library)'
DURATION_TOLERANCE_SECONDS = 2.0
MINIMUM_SYNCED_LINES = 3
AUDIO_EXTENSIONS = ('.flac', '.mp3')

TIMESTAMP_PATTERN = re.compile(r'^\[(\d+):(\d{1,2})(?:[.:](\d{1,3}))?\]')
FEATURING_BRACKETED = re.compile(r'[\(\[]\s*(feat|ft|featuring|with)\b\.?[^\)\]]*[\)\]]', re.IGNORECASE)
FEATURING_TRAILING = re.compile(r'\s(feat|ft|featuring)\b\.?\s.*$', re.IGNORECASE)
REMASTER_BRACKETED = re.compile(r'[\(\[][^\)\]]*remaster[^\)\]]*[\)\]]', re.IGNORECASE)
REMASTER_TRAILING = re.compile(r'\s-\s[^-]*remaster.*$', re.IGNORECASE)
ARTIST_SEPARATORS = re.compile(r'\s*(?:,|;|/|&|\+|\bx\b|\band\b|\bfeat\b\.?|\bft\b\.?|\bfeaturing\b|\bwith\b|\bvs\b\.?)\s*', re.IGNORECASE)


# ---------- reading tags ----------

def read_flac(path):
    with open(path, 'rb') as audio_file:
        header = audio_file.read(10)
        if header[:3] == b'ID3':
            id3_size = (header[6] << 21) | (header[7] << 14) | (header[8] << 7) | header[9]
            audio_file.seek(10 + id3_size)
            header = audio_file.read(4)
        else:
            audio_file.seek(4)
            header = header[:4]
        if header[:4] != b'fLaC':
            raise ValueError('not a FLAC file')
        duration = None
        tags = {}
        is_last_block = False
        while not is_last_block:
            block_header = audio_file.read(4)
            if len(block_header) < 4:
                break
            is_last_block = bool(block_header[0] & 0x80)
            block_type = block_header[0] & 0x7F
            block_length = int.from_bytes(block_header[1:4], 'big')
            if block_type == 0:
                streaminfo = audio_file.read(block_length)
                packed = int.from_bytes(streaminfo[10:18], 'big')
                sample_rate = packed >> 44
                total_samples = packed & 0xFFFFFFFFF
                if sample_rate and total_samples:
                    duration = total_samples / sample_rate
            elif block_type == 4:
                comment_block = audio_file.read(block_length)
                vendor_length = struct.unpack_from('<I', comment_block, 0)[0]
                offset = 4 + vendor_length
                comment_count = struct.unpack_from('<I', comment_block, offset)[0]
                offset += 4
                for _ in range(comment_count):
                    comment_length = struct.unpack_from('<I', comment_block, offset)[0]
                    offset += 4
                    comment = comment_block[offset:offset + comment_length].decode('utf-8', 'replace')
                    offset += comment_length
                    if '=' in comment:
                        key, value = comment.split('=', 1)
                        tags.setdefault(key.upper(), []).append(value)
            else:
                audio_file.seek(block_length, 1)
            if duration is not None and tags:
                break
    return duration, tags


def read_with_ffprobe(path):
    output = subprocess.run(
        ['ffprobe', '-v', 'quiet', '-print_format', 'json', '-show_format', path],
        capture_output=True, text=True, check=True
    ).stdout
    file_format = json.loads(output)['format']
    tags = {}
    for key, value in (file_format.get('tags') or {}).items():
        tags.setdefault(key.upper(), []).append(value)
    duration = float(file_format['duration']) if file_format.get('duration') else None
    return duration, tags


def read_track(path):
    if path.lower().endswith('.flac'):
        return read_flac(path)
    return read_with_ffprobe(path)


# ---------- matching ----------

def normalize(text):
    text = unicodedata.normalize('NFKD', text)
    text = ''.join(character for character in text if not unicodedata.combining(character))
    text = text.casefold().replace('&', ' and ')
    text = re.sub(r"[‘’`']", '', text)
    text = re.sub(r'[^\w\s]', ' ', text)
    return re.sub(r'\s+', ' ', text).strip()


def normalize_title(title):
    title = FEATURING_BRACKETED.sub('', title)
    title = FEATURING_TRAILING.sub('', title)
    title = REMASTER_BRACKETED.sub('', title)
    title = REMASTER_TRAILING.sub('', title)
    return normalize(title)


def artist_names(text):
    names = {normalize(text)}
    for part in ARTIST_SEPARATORS.split(text):
        if part and part.strip():
            names.add(normalize(part))
    names.discard('')
    return names


def artists_match(our_artists, their_artist):
    ours = set()
    for artist in our_artists:
        ours |= artist_names(artist)
    return bool(ours & artist_names(their_artist))


def parse_synced(synced_text):
    times = []
    for line in synced_text.splitlines():
        match = TIMESTAMP_PATTERN.match(line.strip())
        if match:
            minutes, seconds, fraction = match.groups()
            fraction_seconds = int(fraction) / (10 ** len(fraction)) if fraction else 0.0
            times.append(int(minutes) * 60 + int(seconds) + fraction_seconds)
    return times


def synced_is_sane(synced_text, duration):
    times = parse_synced(synced_text)
    if len(times) < MINIMUM_SYNCED_LINES:
        return False, 'too few timed lines'
    if any(later < earlier for earlier, later in zip(times, times[1:])):
        return False, 'timestamps go backwards'
    if times[-1] > duration + 1.0:
        return False, 'timestamps run past the end of the track'
    return True, ''


def clean_text(text):
    lines = [line.rstrip() for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    while lines and not lines[-1]:
        lines.pop()
    while lines and not lines[0]:
        lines.pop(0)
    return '\n'.join(lines) + '\n' if lines else ''


def verify(record, title, our_artists, duration):
    """Return None if the record is a proven match, else the reason it is not."""
    their_duration = record.get('duration')
    if their_duration is None or abs(float(their_duration) - duration) > DURATION_TOLERANCE_SECONDS:
        return 'length differs'
    if normalize_title(record.get('trackName') or '') != normalize_title(title):
        return 'title differs'
    if not artists_match(our_artists, record.get('artistName') or ''):
        return 'artist differs'
    return None


# ---------- LRCLIB ----------

request_lock = threading.Lock()
last_request_time = [0.0]
minimum_request_interval = [0.3]


def lrclib_request(endpoint, parameters):
    url = f'{API_BASE}/{endpoint}?{urllib.parse.urlencode(parameters)}'
    for attempt in range(6):
        with request_lock:
            wait_seconds = last_request_time[0] + minimum_request_interval[0] - time.monotonic()
            if wait_seconds > 0:
                time.sleep(wait_seconds)
            last_request_time[0] = time.monotonic()
        try:
            request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
            with urllib.request.urlopen(request, timeout=40) as response:
                return json.load(response)
        except urllib.error.HTTPError as http_error:
            if http_error.code == 404:
                return None
            if http_error.code == 400:
                return None
            retry_reason = f'HTTP {http_error.code}'
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as network_error:
            retry_reason = str(network_error)
        time.sleep(min(60, 2 ** attempt + random.random()))
    raise RuntimeError(f'LRCLIB request failed after retries: {retry_reason}')


def choose_lyrics(record, duration):
    """Turn a verified record into (status, kind, lyrics, note)."""
    if record.get('instrumental'):
        return 'instrumental', None, None, ''
    synced = clean_text(record.get('syncedLyrics') or '')
    plain = clean_text(record.get('plainLyrics') or '')
    note = ''
    if synced:
        sane, reason = synced_is_sane(synced, duration)
        if sane:
            return 'found', 'synced', synced, ''
        note = f'synced rejected: {reason}'
    if plain:
        return 'found', 'plain', plain, note
    return 'rejected', None, None, note or 'no lyrics in record'


def has_good_synced(record, duration):
    synced = clean_text(record.get('syncedLyrics') or '')
    return bool(synced) and synced_is_sane(synced, duration)[0]


def look_up(title, album, our_artists, duration):
    """Find a verified record, preferring one whose synced lyrics pass the checks.

    LRCLIB often holds several copies of a song; the exact lookup can return a plain-only
    copy while others of the same length are synced, so a plain result triggers a search too.
    """
    attempts = []
    candidate_artists = []
    for artist in our_artists:
        if artist and artist not in candidate_artists:
            candidate_artists.append(artist)

    best_rejection = None
    exact_record = None
    for artist in candidate_artists[:3]:
        parameters = {'artist_name': artist, 'track_name': title, 'duration': round(duration)}
        if album:
            parameters['album_name'] = album
        record = lrclib_request('get', parameters)
        attempts.append(f'get:{artist}')
        if record:
            reason = verify(record, title, our_artists, duration)
            if reason is None:
                if record.get('instrumental') or has_good_synced(record, duration):
                    return record, 'get', attempts
                exact_record = record
                break
            best_rejection = best_rejection or reason

    results = lrclib_request('search', {'track_name': title, 'artist_name': candidate_artists[0]}) or []
    attempts.append('search')
    verified = [record for record in results if verify(record, title, our_artists, duration) is None]
    synced_records = [record for record in verified if has_good_synced(record, duration)]
    if synced_records:
        synced_records.sort(key=lambda record: abs(float(record['duration']) - duration))
        return synced_records[0], 'get+search' if exact_record else 'search', attempts
    if exact_record:
        return exact_record, 'get', attempts
    if verified:
        verified.sort(key=lambda record: (
            not record.get('plainLyrics'),
            abs(float(record['duration']) - duration)
        ))
        return verified[0], 'search', attempts
    if results and not best_rejection:
        best_rejection = verify(results[0], title, our_artists, duration)
    return None, best_rejection, attempts


def process(library_root, relative_path):
    full_path = os.path.join(library_root, relative_path)
    result = {'path': relative_path}
    try:
        duration, tags = read_track(full_path)
        title = (tags.get('TITLE') or [''])[0].strip()
        album = (tags.get('ALBUM') or [''])[0].strip()
        artists = [artist.strip() for artist in tags.get('ARTIST', []) if artist.strip()]
        album_artist = (tags.get('ALBUMARTIST') or tags.get('ALBUM_ARTIST') or [''])[0].strip()
        our_artists = artists + ([album_artist] if album_artist and album_artist not in artists else [])
        result.update({'title': title, 'album': album, 'artists': our_artists, 'duration': duration})
        if not title or not our_artists or not duration:
            result.update({'status': 'skipped', 'note': 'missing title, artist or length'})
            return result
        record, via_or_reason, attempts = look_up(title, album, our_artists, duration)
        result['attempts'] = attempts
        if record is None:
            result.update({'status': 'not_found', 'note': via_or_reason or ''})
            return result
        status, kind, lyrics, note = choose_lyrics(record, duration)
        result.update({
            'status': status, 'kind': kind, 'lyrics': lyrics, 'note': note, 'via': via_or_reason,
            'lrclib': {
                'id': record.get('id'), 'artist': record.get('artistName'), 'title': record.get('trackName'),
                'album': record.get('albumName'), 'duration': record.get('duration')
            }
        })
    except Exception as error:  # recorded and retried on the next run
        result.update({'status': 'error', 'note': f'{type(error).__name__}: {error}'})
    return result


def find_tracks(library_root):
    tracks = []
    for directory, _directories, files in os.walk(library_root):
        for file_name in files:
            if file_name.lower().endswith(AUDIO_EXTENSIONS):
                tracks.append(os.path.relpath(os.path.join(directory, file_name), library_root))
    tracks.sort()
    return tracks


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--library', default='/mnt/media/music')
    parser.add_argument('--results', default=os.path.expanduser('~/.local/share/music-lyrics/results.jsonl'))
    parser.add_argument('--sample', type=int, default=0, help='only look up this many random tracks')
    parser.add_argument('--workers', type=int, default=4)
    parser.add_argument('--interval', type=float, default=0.3, help='minimum seconds between requests')
    parser.add_argument('--retry-not-found', action='store_true', help='look up not_found tracks again')
    parser.add_argument('--upgrade-plain', action='store_true',
                        help='look up tracks that only got plain lyrics again, in case a synced copy exists')
    arguments = parser.parse_args()
    minimum_request_interval[0] = arguments.interval

    os.makedirs(os.path.dirname(os.path.abspath(arguments.results)), exist_ok=True)
    done = {}
    if os.path.exists(arguments.results):
        with open(arguments.results, encoding='utf-8') as results_file:
            for line in results_file:
                if line.strip():
                    entry = json.loads(line)
                    done[entry['path']] = 'found_plain' if entry.get('kind') == 'plain' else entry['status']
    retry_statuses = {'error'} | ({'not_found'} if arguments.retry_not_found else set()) \
        | ({'found_plain'} if arguments.upgrade_plain else set())

    tracks = find_tracks(arguments.library)
    pending = [track for track in tracks if done.get(track) in (None, *retry_statuses)]
    print(f'{len(tracks)} tracks, {len(tracks) - len(pending)} already done', flush=True)
    if arguments.sample:
        random.seed(13)
        pending = random.sample(pending, min(arguments.sample, len(pending)))
    print(f'{len(pending)} to look up', flush=True)

    counts = {}
    started = time.monotonic()
    with open(arguments.results, 'a', encoding='utf-8') as results_file, \
            concurrent.futures.ThreadPoolExecutor(arguments.workers) as executor:
        futures = [executor.submit(process, arguments.library, track) for track in pending]
        for finished_count, future in enumerate(concurrent.futures.as_completed(futures), 1):
            result = future.result()
            results_file.write(json.dumps(result, ensure_ascii=False) + '\n')
            results_file.flush()
            label = result['status'] + (f":{result['kind']}" if result.get('kind') else '')
            counts[label] = counts.get(label, 0) + 1
            if finished_count % 100 == 0 or finished_count == len(pending):
                elapsed = time.monotonic() - started
                remaining = elapsed / finished_count * (len(pending) - finished_count)
                summary = ', '.join(f'{key} {value}' for key, value in sorted(counts.items()))
                print(f'{finished_count}/{len(pending)} ({elapsed / 60:.0f} min, ~{remaining / 60:.0f} min left): {summary}',
                      flush=True)


if __name__ == '__main__':
    sys.exit(main())
