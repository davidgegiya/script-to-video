#!/usr/bin/env python3
"""Local production manifests, content keys and technical export checks. No network."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import subprocess
import sys
from fractions import Fraction


MAX_VIDEO_SECONDS = 180
DEFAULT_ENDPOINTS = {
    'motion': 'minimax/h3-max-turbo/image-to-video',
    'talking': 'minimax/h3-max/lip-sync/image-to-video',
}
HEX = re.compile(r'^[0-9a-f]{64}$')


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def sha(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_hash(value):
    raw = json.dumps(value, sort_keys=True, ensure_ascii=False,
                     separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def positive_int(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def parse_aspect_ratio(value):
    try:
        ratio = Fraction(str(value).replace(':', '/'))
    except (ValueError, ZeroDivisionError) as error:
        raise ValueError('Expected a positive aspect ratio such as 9:16') from error
    if ratio <= 0:
        raise ValueError('Expected a positive aspect ratio such as 9:16')
    return ratio


def is_asset(value):
    return (isinstance(value, dict) and isinstance(value.get('path'), str)
            and bool(value['path']) and isinstance(value.get('sha256'), str)
            and HEX.fullmatch(value['sha256']) is not None)


def asset_errors(node, base, label='manifest'):
    errors = []
    if isinstance(node, dict):
        if 'path' in node and 'sha256' in node:
            filename, expected = node['path'], node['sha256']
            if not isinstance(filename, str) or not filename:
                errors.append(f'{label}: asset path is missing')
            elif not isinstance(expected, str) or not HEX.fullmatch(expected):
                errors.append(f'{label}: invalid SHA-256')
            else:
                path = (base / filename).resolve()
                if not path.is_file():
                    errors.append(f'{label}: missing file {filename}')
                elif sha(path) != expected:
                    errors.append(f'{label}: file content differs from recorded SHA-256: {filename}')
        for key, value in node.items():
            errors.extend(asset_errors(value, base, f'{label}.{key}'))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            errors.extend(asset_errors(value, base, f'{label}[{index}]'))
    return errors


def picture_basis(manifest):
    """Creative inputs remain locked while TALKING generated results may arrive later."""
    keys = ('schema_version', 'project_id', 'episode_id', 'screenplay', 'profile',
            'voice_cast', 'lines', 'master_audio', 'timeline')
    basis = {key: manifest.get(key) for key in keys}
    shots = []
    for shot in manifest.get('shots', []):
        if not isinstance(shot, dict):
            raise ValueError('Every shot must be an object')
        excluded = {'status', 'request_id', 'billing', 'metrics', 'result'}
        if shot.get('type') == 'TALKING':
            excluded.add('source')
        shots.append({k: v for k, v in shot.items() if k not in excluded})
    basis['shots'] = shots
    return basis


def check_manifest(manifest, base, stage='plan', verify_files=False):
    errors, warnings = [], []
    if not isinstance(manifest, dict):
        return ['Manifest must be an object'], warnings
    if manifest.get('schema_version') != 1:
        errors.append('schema_version must be 1')
    for key in ('project_id', 'episode_id'):
        if not isinstance(manifest.get(key), str) or not manifest[key].strip():
            errors.append(f'{key} must be a nonempty string')
    profile = manifest.get('profile') or {}
    if not isinstance(profile, dict):
        return errors + ['profile must be an object'], warnings
    for route, expected in DEFAULT_ENDPOINTS.items():
        model = profile.get(route) or {}
        if not isinstance(model, dict):
            errors.append(f'profile.{route} must be an object')
            continue
        if not model.get('endpoint'):
            errors.append(f'profile.{route}.endpoint is required')
        elif model['endpoint'] != expected:
            warnings.append(f'{route}: endpoint differs from the selected fal profile; verify project authorization and adapter')
        if model.get('resolution') not in ('480P', '768P', '1080P', '2K'):
            errors.append(f'profile.{route}.resolution is invalid')
        elif model['resolution'] != '768P':
            warnings.append(f'{route}: generation resolution differs from the 768P default')
    export = profile.get('export') or {}
    if not isinstance(export, dict):
        return errors + ['profile.export must be an object'], warnings
    for key in ('width', 'height'):
        if not positive_int(export.get(key)) or export[key] % 2:
            errors.append(f'profile.export.{key} must be a positive even integer')
    if export.get('aspect_ratio') is not None:
        try:
            aspect = parse_aspect_ratio(export['aspect_ratio'])
        except ValueError:
            errors.append('profile.export.aspect_ratio must be a positive ratio such as 9:16')
        else:
            width, height = export.get('width'), export.get('height')
            if positive_int(width) and positive_int(height) and Fraction(width, height) != aspect:
                errors.append('profile.export dimensions do not match the declared aspect_ratio')
    try:
        fps = Fraction(str(export.get('fps')))
        if not math.isfinite(float(fps)) or fps <= 0:
            raise ValueError()
    except (ValueError, TypeError, ZeroDivisionError, OverflowError):
        fps = None
        errors.append('profile.export.fps must be a positive finite number or fraction')
    if not isinstance(export.get('subtitles'), bool):
        errors.append('profile.export.subtitles must be boolean')
    screenplay = manifest.get('screenplay')
    if not is_asset(screenplay):
        errors.append('screenplay must contain path and sha256')
    indexes = {}
    for name, key in (('voice_cast', 'voice_id'), ('lines', 'line_id'), ('shots', 'shot_id')):
        items = manifest.get(name)
        if not isinstance(items, list):
            errors.append(f'{name} must be an array')
            indexes[name] = {}
            continue
        ids = {}
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get(key), str) or not item[key].strip():
                errors.append(f'{name}: every item needs {key}')
                continue
            if item[key] in ids:
                errors.append(f'{name}: duplicate {key} {item[key]}')
            ids[item[key]] = item
        indexes[name] = ids
    for line in indexes['lines'].values():
        if line.get('voice_id') not in indexes['voice_cast']:
            errors.append(f'line {line["line_id"]}: unknown voice_id')
        if not isinstance(line.get('text'), str) or not line['text'].strip():
            errors.append(f'line {line["line_id"]}: text is required')
        if stage == 'lipsync':
            if not is_asset(line.get('wav')):
                errors.append(f'line {line["line_id"]}: selected wav must contain path and sha256')
            voice = indexes['voice_cast'].get(line.get('voice_id'), {})
            if not line.get('voice_revision') or line.get('voice_revision') != voice.get('revision'):
                errors.append(f'line {line["line_id"]}: voice revision does not match selected cast')
    for shot in indexes['shots'].values():
        if shot.get('type') not in ('STATIC', 'MOTION', 'TALKING'):
            errors.append(f'shot {shot["shot_id"]}: invalid type')
        if stage == 'lipsync' and shot.get('type') == 'TALKING':
            for key in ('image', 'audio'):
                asset = shot.get(key)
                if not is_asset(asset):
                    errors.append(f'shot {shot["shot_id"]}: {key} must contain path and sha256')
    timeline = manifest.get('timeline')
    cursor = 0
    if not isinstance(timeline, list) or not timeline:
        errors.append('timeline must be a nonempty primary video track')
    else:
        for index, item in enumerate(timeline):
            if not isinstance(item, dict):
                errors.append(f'timeline[{index}] must be an object')
                continue
            if item.get('shot_id') not in indexes['shots']:
                errors.append(f'timeline[{index}]: unknown shot_id')
            start, frames = item.get('start_frame'), item.get('frames')
            if not isinstance(start, int) or isinstance(start, bool) or start != cursor:
                errors.append(f'timeline[{index}]: expected start_frame {cursor}; gap/overlap or invalid frame')
            if not positive_int(frames):
                errors.append(f'timeline[{index}]: frames must be a positive integer')
            else:
                cursor += frames
            trim = item.get('trim_before_frames', 0)
            if not isinstance(trim, int) or isinstance(trim, bool) or trim < 0:
                errors.append(f'timeline[{index}]: trim_before_frames must be a nonnegative integer')
            source = indexes['shots'].get(item.get('shot_id'), {}).get('source') or {}
            count = source.get('frames_at_timeline_fps') if isinstance(source, dict) else None
            if positive_int(count) and positive_int(frames) and isinstance(trim, int) and trim + frames > count:
                errors.append(f'timeline[{index}]: selected range exceeds conformed source frames')
        if fps is not None and cursor > MAX_VIDEO_SECONDS * fps:
            errors.append(f'Timeline exceeds the {MAX_VIDEO_SECONDS}-second limit')
    basis = picture_basis(manifest) if isinstance(manifest.get('shots'), list) and all(isinstance(s, dict) for s in manifest['shots']) else {}
    if verify_files or stage == 'lipsync':
        errors.extend(asset_errors(basis, base))
    if stage == 'lipsync':
        if not is_asset(manifest.get('master_audio')):
            errors.append('A selected master_audio asset is required before final lip-sync')
        approval = manifest.get('picture_approval')
        if not isinstance(approval, dict):
            errors.append('Full user acceptance of the finished video without lip-sync is required')
        else:
            if approval.get('approved_by') != 'user' or not str(approval.get('evidence') or '').strip():
                errors.append('picture_approval requires actual user evidence, not an editorial self-check')
            if approval.get('without_lipsync') is not True:
                errors.append('picture_approval must identify the finished version without lip-sync')
            video = approval.get('video')
            if not is_asset(video):
                errors.append('picture_approval.video must contain path and sha256')
            else:
                errors.extend(asset_errors(video, base, 'picture_approval.video'))
            if approval.get('basis_sha256') != canonical_hash(basis):
                errors.append('Picture acceptance is stale: creative inputs/timeline differ from approved basis')
    warnings.append('This check cannot establish real user consent, story clarity, acting, voice age, or visual lip-sync quality.')
    return errors, warnings


def job_fingerprint(spec, base):
    if not isinstance(spec, dict) or not spec.get('endpoint') or not isinstance(spec.get('parameters'), dict):
        raise ValueError('Job spec requires endpoint and a parameters object')
    files = spec.get('files')
    if not isinstance(files, dict) or not files:
        raise ValueError('Job spec requires a nonempty files map (role: local path)')
    digests = {}
    for role, filename in files.items():
        if not isinstance(filename, str) or not filename:
            raise ValueError(f'Invalid file path for {role}')
        digests[role] = sha((base / filename).resolve())
    identity = {'endpoint': spec['endpoint'], 'parameters': spec['parameters'],
                'files_sha256': digests, 'take_id': spec.get('take_id')}
    return {'fingerprint': canonical_hash(identity), 'files_sha256': digests}


def verify_export(args):
    path = Path(args.video).resolve()
    data = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-count_frames', '-show_streams', '-show_format', '-of', 'json', str(path)],
        capture_output=True, text=True, check=True).stdout)
    streams = data.get('streams', [])
    videos = [s for s in streams if s.get('codec_type') == 'video']
    audios = [s for s in streams if s.get('codec_type') == 'audio']
    errors = []
    if len(videos) != 1:
        errors.append('Expected exactly one video stream')
    video = videos[0] if videos else {}
    for field in ('width', 'height'):
        if video.get(field) != getattr(args, field):
            errors.append(f'Unexpected {field}: {video.get(field)}')
    aspect_ratio = getattr(args, 'aspect_ratio', None)
    width, height = video.get('width'), video.get('height')
    if aspect_ratio is not None and positive_int(width) and positive_int(height):
        expected_aspect = parse_aspect_ratio(aspect_ratio)
        display_ratio = video.get('display_aspect_ratio')
        actual_aspect = (Fraction(width, height) if display_ratio in (None, 'N/A', '0:1')
                         else parse_aspect_ratio(display_ratio))
        rotation = next((item['rotation'] for item in video.get('side_data_list', ())
                         if 'rotation' in item), 0)
        if int(rotation) % 180 == 90:
            actual_aspect = 1 / actual_aspect
        if actual_aspect != expected_aspect:
            errors.append(f'Unexpected display aspect ratio: {actual_aspect.numerator}:{actual_aspect.denominator}')
    expected_fps = Fraction(args.fps)
    if expected_fps <= 0:
        raise ValueError('Expected fps must be positive')
    for field in ('avg_frame_rate', 'r_frame_rate'):
        if Fraction(video.get(field, '0/1')) != expected_fps:
            errors.append(f'Unexpected {field}: {video.get(field)}')
    if video.get('nb_read_frames') != str(args.frames):
        errors.append(f'Unexpected decoded frame count: {video.get("nb_read_frames")}')
    if video.get('codec_name') != 'h264':
        errors.append('Expected H.264 video')
    if not audios or any(s.get('codec_name') != 'aac' for s in audios):
        errors.append('Expected AAC audio')
    if not args.allow_subtitles and any(s.get('codec_type') == 'subtitle' for s in streams):
        errors.append('Subtitle stream exists but subtitles were not requested')
    if 'mp4' not in data.get('format', {}).get('format_name', '').split(','):
        errors.append('Expected MP4 container')
    expected_seconds = args.frames / expected_fps
    actual_seconds = float(data.get('format', {}).get('duration', 0))
    if not math.isfinite(actual_seconds) or actual_seconds <= 0:
        errors.append('Cannot verify MP4 duration')
    elif actual_seconds > MAX_VIDEO_SECONDS or expected_seconds > MAX_VIDEO_SECONDS:
        errors.append(f'Export exceeds the {MAX_VIDEO_SECONDS}-second limit')
    if abs(actual_seconds - expected_seconds) > max(0.1, 1 / float(expected_fps)):
        errors.append('Container duration differs from expected timeline')
    decoded = subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-v', 'error', '-xerror',
                              '-i', str(path), '-map', '0:v:0', '-map', '0:a?', '-f', 'null', '-'],
                             capture_output=True, text=True)
    if decoded.returncode:
        errors.append('Full decode failed: ' + decoded.stderr[-1500:])
    return {'ok': not errors, 'path': str(path), 'sha256': sha(path), 'errors': errors,
            'full_decode_succeeded': decoded.returncode == 0, 'probe': data,
            'limits': 'Technical check only. Burned-in captions, acting, story, perceived voice age and lip sync require review.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init')
    init.add_argument('root')
    init.add_argument('--project-id', required=True)
    init.add_argument('--episode-id', default='episode-001')
    check = sub.add_parser('check')
    check.add_argument('manifest')
    check.add_argument('--stage', choices=('plan', 'lipsync'), default='plan')
    check.add_argument('--verify-files', action='store_true')
    fingerprint = sub.add_parser('fingerprint')
    fingerprint.add_argument('spec')
    fingerprint.add_argument('--picture-basis', action='store_true')
    export = sub.add_parser('verify-export')
    export.add_argument('video')
    export.add_argument('--width', required=True, type=int)
    export.add_argument('--height', required=True, type=int)
    export.add_argument('--aspect-ratio', help='Expected display ratio, for example 9:16')
    export.add_argument('--fps', required=True)
    export.add_argument('--frames', required=True, type=int)
    export.add_argument('--allow-subtitles', action='store_true')
    export.add_argument('--report')
    args = parser.parse_args()
    if args.command == 'init':
        root = Path(args.root).resolve()
        root.mkdir(parents=True, exist_ok=True)
        template = Path(__file__).resolve().parents[1] / 'assets' / 'production-template.json'
        manifest = read(template)
        manifest.update(project_id=args.project_id, episode_id=args.episode_id)
        target = root / 'production.json'
        with target.open('x', encoding='utf-8') as stream:
            json.dump(manifest, stream, ensure_ascii=False, indent=2)
            stream.write('\n')
        result = {'created': str(target), 'status': 'draft; fill screenplay, format, voices, shots and timeline before check'}
    elif args.command == 'check':
        path = Path(args.manifest).resolve()
        errors, warnings = check_manifest(read(path), path.parent, args.stage, args.verify_files)
        result = {'ok': not errors, 'stage': args.stage, 'errors': errors, 'warnings': warnings}
    elif args.command == 'fingerprint':
        path = Path(args.spec).resolve()
        spec = read(path)
        if args.picture_basis:
            basis = picture_basis(spec)
            errors = asset_errors(basis, path.parent)
            if errors:
                raise ValueError('; '.join(errors))
            result = {'basis_sha256': canonical_hash(basis)}
        else:
            result = job_fingerprint(spec, path.parent)
    else:
        if min(args.width, args.height, args.frames) <= 0:
            raise ValueError('Expected dimensions and frame count must be positive')
        if args.report and Path(args.report).resolve() == Path(args.video).resolve():
            raise ValueError('Report path cannot overwrite the video')
        result = verify_export(args)
        if args.report:
            report = Path(args.report).resolve()
            report.parent.mkdir(parents=True, exist_ok=True)
            temporary = report.with_name(report.name + '.partial')
            temporary.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
            temporary.replace(report)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get('ok', True) else 1


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
