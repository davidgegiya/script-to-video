"""Offline behavioral checks; all generated fixtures live in temporary directories."""
import argparse
import copy
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import production as p


class ProductionChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='script-to-video-test-')
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.manifest = p.read(Path(__file__).resolve().parents[1] / 'assets/production-template.json')
        self.manifest['screenplay'] = self.asset('screenplay.md', b'A visitor brings a document.')
        self.manifest['profile']['export'].update(width=64, height=96)
        self.manifest['voice_cast'] = [{'voice_id': 'speaker', 'revision': 'ref-001',
                                       'reference': self.asset('reference.wav', b'original-reference')}]
        self.manifest['lines'] = [{'line_id': 'line-001', 'voice_id': 'speaker',
                                  'voice_revision': 'ref-001', 'text': 'Добрый день.',
                                  'wav': self.asset('line.wav', b'original-line')}]
        self.manifest['master_audio'] = self.asset('master.wav', b'master')
        self.manifest['shots'] = [
            {'shot_id': 'action', 'type': 'MOTION', 'image': self.asset('action.png', b'action-image'),
             'source': {**self.asset('action.mp4', b'action-source'), 'frames_at_timeline_fps': 24}},
            {'shot_id': 'speech', 'type': 'TALKING', 'image': self.asset('portrait.png', b'portrait'),
             'audio': self.asset('padded.wav', b'padded-line'), 'seed': 1001},
        ]
        self.manifest['timeline'] = [
            {'shot_id': 'action', 'start_frame': 0, 'frames': 24, 'trim_before_frames': 0},
            {'shot_id': 'speech', 'start_frame': 24, 'frames': 24, 'trim_before_frames': 0},
        ]

    def asset(self, name, contents):
        path = self.base / name
        path.write_bytes(contents)
        return {'path': name, 'sha256': p.sha(path)}

    def approve_fixture(self):
        # Synthetic test evidence only. This does not write a production approval.
        self.manifest['picture_approval'] = {
            'approved_by': 'user', 'without_lipsync': True,
            'evidence': 'Synthetic acceptance fixture, isolated test only.',
            'video': self.asset('picture.mp4', b'accepted-picture-fixture'),
            'basis_sha256': p.canonical_hash(p.picture_basis(self.manifest)),
        }

    def test_valid_plan(self):
        self.assertEqual(p.check_manifest(self.manifest, self.base, verify_files=True)[0], [])

    def test_timeline_limit_includes_last_frame_at_project_fps(self):
        for fps, max_frames in [(24, 4320), ('30000/1001', 5394)]:
            with self.subTest(fps=fps):
                self.manifest['profile']['export']['fps'] = fps
                last = self.manifest['timeline'][-1]
                last['frames'] = max_frames - last['start_frame']
                self.assertEqual(p.check_manifest(self.manifest, self.base)[0], [])
                last['frames'] += 1
                errors, _ = p.check_manifest(self.manifest, self.base)
                self.assertTrue(any('180-second limit' in error for error in errors), errors)

    def test_declared_aspect_ratio_matches_the_export_canvas(self):
        export = self.manifest['profile']['export']
        export.update(width=768, height=1344, aspect_ratio='9:16')
        errors, _ = p.check_manifest(self.manifest, self.base)
        self.assertTrue(any('dimensions do not match' in error for error in errors), errors)
        export.update(width=720, height=1280)
        self.assertEqual(p.check_manifest(self.manifest, self.base)[0], [])
        export['aspect_ratio'] = '9:0'
        self.assertTrue(any('positive ratio' in error for error in p.check_manifest(self.manifest, self.base)[0]))

    def test_init_never_overwrites_existing_manifest(self):
        script = Path(__file__).with_name('production.py')
        command = ['python3', str(script), 'init', str(self.base), '--project-id', 'independent-film']
        first = subprocess.run(command, capture_output=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        before = (self.base / 'production.json').read_bytes()
        second = subprocess.run(command, capture_output=True)
        self.assertNotEqual(second.returncode, 0)
        self.assertEqual((self.base / 'production.json').read_bytes(), before)

    def test_no_paid_lipsync_without_full_acceptance(self):
        errors, _ = p.check_manifest(self.manifest, self.base, 'lipsync')
        self.assertTrue(any('acceptance' in error for error in errors), errors)
        self.manifest['picture_approval'] = {'approved_by': 'editorial', 'evidence': 'Script was approved.'}
        self.assertTrue(p.check_manifest(self.manifest, self.base, 'lipsync')[0])

    def test_valid_acceptance_and_arrival_of_generated_talking_source(self):
        self.approve_fixture()
        self.assertEqual(p.check_manifest(self.manifest, self.base, 'lipsync')[0], [])
        self.manifest['shots'][1]['source'] = self.asset('talking.mp4', b'new-talking-source')
        self.manifest['shots'][1]['request_id'] = 'test-request-only'
        self.assertEqual(p.check_manifest(self.manifest, self.base, 'lipsync')[0], [])

    def test_changed_creative_inputs_invalidate_acceptance(self):
        self.approve_fixture()
        for change in ('text', 'seed', 'timing', 'motion-source'):
            changed = copy.deepcopy(self.manifest)
            if change == 'text':
                changed['lines'][0]['text'] = 'Другой текст.'
            elif change == 'seed':
                changed['shots'][1]['seed'] += 1
            elif change == 'timing':
                changed['timeline'][1]['frames'] += 1
            else:
                changed['shots'][0]['source'] = self.asset('new-action.mp4', b'different-action')
            errors, _ = p.check_manifest(changed, self.base, 'lipsync')
            self.assertTrue(any('stale' in error for error in errors), (change, errors))

    def test_mutating_file_without_updating_metadata_is_detected(self):
        self.approve_fixture()
        (self.base / 'line.wav').write_bytes(b'changed-speech')
        errors, _ = p.check_manifest(self.manifest, self.base, 'lipsync')
        self.assertTrue(any('differs from recorded' in error for error in errors), errors)

    def test_replaced_accepted_video_is_detected(self):
        self.approve_fixture()
        (self.base / 'picture.mp4').write_bytes(b'replaced-picture')
        self.assertTrue(p.check_manifest(self.manifest, self.base, 'lipsync')[0])

    def test_missing_master_and_stale_voice_are_rejected(self):
        self.approve_fixture()
        self.manifest['master_audio'] = {}
        self.manifest['lines'][0]['voice_revision'] = 'wrong-voice-revision'
        errors, _ = p.check_manifest(self.manifest, self.base, 'lipsync')
        self.assertTrue(any('master_audio' in error for error in errors), errors)
        self.assertTrue(any('voice revision' in error for error in errors), errors)

    def test_bad_timeline_ranges_are_rejected(self):
        self.manifest['timeline'][0]['trim_before_frames'] = 3
        self.manifest['timeline'][1]['start_frame'] = 25
        errors, _ = p.check_manifest(self.manifest, self.base)
        self.assertTrue(any('exceeds' in error for error in errors), errors)
        self.assertTrue(any('gap/overlap' in error for error in errors), errors)

    def test_fingerprint_uses_content_parameters_and_intentional_take(self):
        spec = {'endpoint': p.DEFAULT_ENDPOINTS['motion'],
                'parameters': {'seed': 1, 'resolution': '768P'},
                'files': {'image': 'portrait.png'}, 'take_id': 'take-001'}
        first = p.job_fingerprint(spec, self.base)['fingerprint']
        moved = self.base / 'moved'
        moved.mkdir()
        shutil.copy(self.base / 'portrait.png', moved / 'portrait.png')
        self.assertEqual(first, p.job_fingerprint(spec, moved)['fingerprint'])
        changed_take = {**spec, 'take_id': 'take-002'}
        self.assertNotEqual(first, p.job_fingerprint(changed_take, self.base)['fingerprint'])
        changed_parameters = {**spec, 'parameters': {'resolution': '768P', 'seed': 2}}
        self.assertNotEqual(first, p.job_fingerprint(changed_parameters, self.base)['fingerprint'])
        (self.base / 'portrait.png').write_bytes(b'changed-image')
        self.assertNotEqual(first, p.job_fingerprint(spec, self.base)['fingerprint'])


@unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'FFmpeg tools are not installed')
class ExportChecks(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix='script-to-video-export-test-')
        cls.addClassCleanup(cls.temp.cleanup)
        cls.base = Path(cls.temp.name)
        cls.video = cls.base / 'test.mp4'
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
                        '-f', 'lavfi', '-i', 'color=c=gray:s=64x96:r=24:d=1',
                        '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono', '-t', '1',
                        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                        '-movflags', '+faststart', str(cls.video)], check=True)

    def args(self, **overrides):
        return argparse.Namespace(**{'video': str(self.video), 'width': 64, 'height': 96,
                                     'fps': '24', 'frames': 24, 'allow_subtitles': False,
                                     **overrides})

    def test_actual_mp4_full_decode(self):
        result = p.verify_export(self.args())
        self.assertTrue(result['ok'], result['errors'])
        self.assertTrue(result['full_decode_succeeded'])

    def test_three_minutes_allowed_but_extra_audio_rejected(self):
        for audio_seconds in ('180', '180.05'):
            with self.subTest(audio_seconds=audio_seconds):
                target = self.base / f'audio-{audio_seconds}.mp4'
                subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
                                '-f', 'lavfi', '-i', 'color=s=64x96:r=24:d=180',
                                '-f', 'lavfi', '-i', f'anullsrc=r=8000:cl=mono:d={audio_seconds}',
                                '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac',
                                str(target)], check=True)
                result = p.verify_export(self.args(video=str(target), frames=4320))
                if audio_seconds == '180':
                    self.assertTrue(result['ok'], result['errors'])
                else:
                    self.assertFalse(result['ok'])
                    self.assertTrue(any('180-second limit' in error for error in result['errors']),
                                    result['errors'])

    def test_wrong_format_and_frames_fail(self):
        result = p.verify_export(self.args(width=96, fps='30', frames=30))
        self.assertFalse(result['ok'])
        self.assertGreaterEqual(len(result['errors']), 3)

    def test_display_aspect_ratio_accounts_for_pixel_shape(self):
        target = self.base / 'anamorphic.mp4'
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
                        '-i', str(self.video), '-vf', 'setsar=2/1', '-c:v', 'libx264',
                        '-c:a', 'copy', str(target)], check=True)
        self.assertTrue(p.verify_export(self.args(aspect_ratio='2:3'))['ok'])
        wrong = p.verify_export(self.args(video=str(target), aspect_ratio='2:3'))
        self.assertTrue(any('display aspect ratio' in error for error in wrong['errors']), wrong['errors'])
        self.assertTrue(p.verify_export(self.args(video=str(target), aspect_ratio='4:3'))['ok'])

    def test_subtitle_stream_requires_explicit_option(self):
        srt = self.base / 'caption.srt'
        srt.write_text('1\n00:00:00,000 --> 00:00:00,900\nCaption\n')
        target = self.base / 'captioned.mp4'
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
                        '-i', str(self.video), '-i', str(srt), '-map', '0', '-map', '1',
                        '-c', 'copy', '-c:s', 'mov_text', str(target)], check=True)
        self.assertFalse(p.verify_export(self.args(video=str(target)))['ok'])
        self.assertTrue(p.verify_export(self.args(video=str(target), allow_subtitles=True))['ok'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
