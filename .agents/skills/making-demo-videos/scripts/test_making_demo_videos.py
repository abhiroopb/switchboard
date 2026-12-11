"""Tests for the demo video skill. Invented data only.

python test_making_demo_videos.py            unit tests, plus the end-to-end sample when ffmpeg is found
MAKING_DEMO_VIDEOS_E2E=0 python ...          unit tests only
"""
import csv
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cards  # noqa: E402
import cfr  # noqa: E402
import companion  # noqa: E402
import plan as P  # noqa: E402
import quality  # noqa: E402
import retention  # noqa: E402


def zoom(start=6.0, **kw):
    return P.complete_zoom({'start': start, 'interaction_end': start + 0.3, 'kind': 'click', 'scale': 1.6,
                            'cx': .8, 'cy': .8, 'reason': 'invented click', **kw})


class TimingRules(unittest.TestCase):
    def test_card_hold_reads_every_word(self):
        self.assertEqual(P.card_hold(''), 4)
        self.assertEqual(P.card_hold('one two three'), 4)
        self.assertEqual(P.card_hold(' '.join(['w'] * 14)), 5)      # 0.5 + 4 + 0.5
        self.assertEqual(P.card_hold(' '.join(['w'] * 15)), 6)      # rounds up
        self.assertEqual(P.card_timing('A b', {'disclosure': 'c d', 'logo_text': 'e', 'outro_title': 'f'}), (4, 4))

    def test_filename_keeps_title_readable(self):
        self.assertEqual(P.video_filename('Reports: Build a weekly report.'), 'Reports - Build a weekly report.mp4')
        self.assertEqual(P.video_filename('a/b\\c'), 'a - b - c.mp4')
        with self.assertRaises(ValueError):
            P.video_filename(' : ')

    def test_delivery_layout(self):
        paths = P.delivery_paths('x', 'Demo: one')
        self.assertEqual(paths['video.mp4'], 'Demo - one.mp4')
        self.assertEqual(paths['sound-off.mp4'], 'work/Demo - one (sound-off).mp4')
        self.assertEqual(paths['qa.json'], 'work/package/qa.json')

    def test_plan_accepts_click_zoom_and_rejects_cuts(self):
        good = {'source_sha256': 'h', 'zooms': [zoom()], 'mutes': []}
        self.assertIs(P.validate_plan(good, 'h', 12), good)
        with self.assertRaises(ValueError):
            P.validate_plan({**good, 'cuts': []}, 'h', 12)
        with self.assertRaises(ValueError):
            P.validate_plan(good, 'other', 12)

    def test_plan_rejects_bad_zooms(self):
        for bad in (zoom(scale=2.0), zoom(kind='hover'), zoom(start=2.0), zoom(start=10.0),
                    {**zoom(), 'end': 9.0}, zoom(reason=' ')):
            with self.assertRaises(ValueError, msg=bad):
                P.validate_plan({'source_sha256': 'h', 'zooms': [bad], 'mutes': []}, 'h', 12)

    def test_zoom_is_full_view_outside_and_still_during_hold(self):
        events = [zoom()]
        self.assertEqual(P.zoom_crop(events, 1.0, 1280, 720), (0, 0, 1280, 720))
        self.assertEqual(P.zoom_crop(events, 11.0, 1280, 720), (0, 0, 1280, 720))
        hold = [P.zoom_crop(events, t, 1280, 720) for t in (5.8, 6.5, 7.4)]
        self.assertTrue(all(h == hold[0] for h in hold))
        self.assertAlmostEqual(hold[0][2], 1280 / 1.6)
        mid = P.zoom_crop(events, 4.2 + .75, 1280, 720)
        self.assertTrue(hold[0][2] < mid[2] < 1280)

    def test_overlapping_clicks_share_one_wider_crop(self):
        a, b = zoom(6.0, cx=.3, cy=.3), zoom(9.0, cx=.7, cy=.6)
        groups = P.zoom_groups([a, b])
        self.assertEqual(len(groups), 1)
        x, y, size = P.zoom_target(groups[0])
        for e in (a, b):
            self.assertTrue(x <= e['cx'] <= x + size and y <= e['cy'] <= y + size)
        self.assertLess(groups[0]['scale'], 1.6)

    def test_right_edge_crop_remaps_targets(self):
        crop = P.zoom_crop([zoom(cx=.99)], 7.0, 1300, 720, crop_right=20)
        self.assertLessEqual(crop[0] + crop[2], 1280 + 1e-6)
        with self.assertRaises(ValueError):
            P.zoom_crop([], 1, 100, 100, crop_right=1.5)

    def test_mutes_from_fillers_and_pauses(self):
        records = [{'words': [{'word': ' um', 'start': 1.0, 'end': 1.3}, {'word': ' fine', 'start': 1.3, 'end': 1.6}]}]
        log = 'silence_start: 4.0\nsilence_end: 6.0\nsilence_start: 8.0\nsilence_end: 8.5\nsilence_start: 10.5\n'
        mutes = P.automatic_mutes(records, log, 12.0)
        self.assertEqual([m['kind'] for m in mutes], ['filler', 'pause', 'pause'])
        self.assertAlmostEqual(mutes[1]['start'], 4.15)
        self.assertAlmostEqual(mutes[2]['end'], 11.85)
        self.assertIn('between(t,4.15,5.85)', P.mute_filter(mutes))

    def test_music_curve_opens_at_minus_4_and_ducks_to_minus_17(self):
        expr = P.music_gain('t', 5)
        self.assertIn('t/5', expr)                     # rises from silence over the 5 s intro hold
        self.assertIn('(-4-13*', expr)                 # -4 dB opening, ducking 13 dB to -17 dB
        self.assertIn(f'/{P.MUSIC_DUCK}', expr)        # over the 2.4 s duck

    def test_screen_rect_fits_without_stretching(self):
        x, y, w, h = P.fit_screen_rect((160, 80, 1600, 900), 1280, 800)
        self.assertAlmostEqual(w / h, 1280 / 800, places=2)
        self.assertTrue(160 <= x and x + w <= 1760 and 80 <= y and y + h <= 980)
        self.assertEqual(P.screen_rect_pixels({}, 1920, 1080), (160, 80, 1600, 900))


class CropEvidence(unittest.TestCase):
    def test_verify_crops_accepts_planned_motion(self):
        events = [zoom()]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'crops.csv')
            with path.open('w', newline='') as f:
                w = csv.writer(f)
                w.writerow(['source_frame', 'source_seconds', 'output_seconds', 'x', 'y', 'width', 'height'])
                for n in range(12 * 30):
                    t = n / 30
                    w.writerow([n, t, t + 5, *P.zoom_crop(events, t, 1280, 720)])
            result = P.verify_crops(path, events)
        self.assertEqual(result[0]['event_count'], 1)
        self.assertLessEqual(result[0]['max_scale'], 1.6 + 1e-6)
        self.assertLessEqual(result[0]['max_scale_per_second'], .95)


class Captions(unittest.TestCase):
    SRT = '1\n00:00:01,000 --> 00:00:03,000\nA short line.\n\n2\n00:00:03,100 --> 00:00:05,000\nAnother one.\n'

    def test_report_and_shift(self):
        self.assertTrue(quality.caption_report(self.SRT, 6)['pass'])
        shifted = quality.shift_srt(self.SRT, 5)
        cues = quality.read_srt(shifted)
        self.assertEqual(cues[0]['start'], 6.0)
        self.assertEqual([c['text'] for c in cues], ['A short line.', 'Another one.'])
        bad = '1\n00:00:01,000 --> 00:00:01,400\n' + 'x' * 50 + '\n'
        self.assertFalse(quality.caption_report(bad, 6)['pass'])
        self.assertFalse(quality.caption_report('', 6)['pass'])

    def test_fade_report(self):
        offset, duration, fade = 4, 10, 1.6
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'fade.csv')
            with path.open('w', newline='') as f:
                w = csv.writer(f)
                w.writerow(['output_seconds', 'intro_alpha', 'outro_alpha', 'held'])
                for n in range(duration * 30):
                    s = n / 30
                    w.writerow([offset + s, .5 + .5 * math.cos(math.pi * min(1, s / fade)),
                                .5 - .5 * math.cos(math.pi * max(0, (s - duration + fade) / fade)), 0])
            self.assertTrue(quality.fade_report(path, offset, duration, fade, 1 / 30)['pass'])


class Cadence(unittest.TestCase):
    def data(self, gaps):
        times, t = [], 0.0
        for g in gaps:
            times.append(t)
            t += g
        return {'streams': [{'r_frame_rate': '30/1', 'avg_frame_rate': '30/1', 'width': 1920, 'height': 1080,
                             'time_base': '1/30000'}],
                'format': {'duration': str(t)},
                'packets': [{'pts_time': str(a), 'duration_time': str(g)} for a, g in zip(times, gaps)]}

    def test_cfr_check(self):
        self.assertTrue(cfr.check(self.data([1 / 30] * 90))['pass'])
        with self.assertRaises(ValueError):
            cfr.check(self.data([1 / 30] * 40 + [1 / 60, 1 / 20] + [1 / 30] * 40))
        with self.assertRaises(ValueError):
            cfr.check(self.data([1 / 30] * 90), player_duration=4.0)


class Companion(unittest.TestCase):
    def test_bounds(self):
        clips = [{'start': 0, 'end': 5, 'caption': '', 'kind': 'card'},
                 {'start': 6, 'end': 46, 'caption': 'The report opens with three charts.'},
                 {'start': 50, 'end': 55, 'caption': '', 'kind': 'card'}]
        self.assertEqual(companion.validate(clips, 60), 50)
        self.assertEqual(companion.validate(clips[:2], 60), 45)
        with self.assertRaises(ValueError):
            companion.validate(clips[1:2], 60)                                  # 40 s is too short
        with self.assertRaises(ValueError):
            companion.validate([dict(clips[1], caption='')], 60)


class Cards(unittest.TestCase):
    def test_drawn_and_prepared(self):
        profile = {'outro_title': 'See it', 'disclosure': 'Sample data.', 'footer': 'EXAMPLE', '_dir': '.'}
        with tempfile.TemporaryDirectory() as tmp:
            info = cards.prepare(profile, 'Area: Do a thing', (1920, 1080), Path(tmp))
            self.assertEqual(info['mode'], 'drawn')
            for kind in cards.KINDS:
                with cards.Image.open(Path(tmp, f'{kind}.png')) as image:
                    self.assertEqual(image.size, (1920, 1080))
            for kind in cards.KINDS:
                cards.Image.new('RGB', (1280, 720), 'white').save(Path(tmp, f'p-{kind}.png'))
            prepared = {**profile, '_dir': tmp, 'cards_title': 'Old title',
                        'cards': {k: f'p-{k}.png' for k in cards.KINDS}}
            with self.assertRaises(ValueError):
                cards.prepare(prepared, 'New title', (1920, 1080), Path(tmp))
            info = cards.prepare({**prepared, 'cards_title': 'New title'}, 'New title', (1920, 1080), Path(tmp))
            self.assertTrue(info['cards']['intro']['upscaled'])


class Retention(unittest.TestCase):
    def test_moves_only_unkept_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            out = tmp / 'video'
            (out / 'work/package').mkdir(parents=True)
            (out / 'work/run-old').mkdir()
            (out / 'work/run-new').mkdir()
            (out / 'work/previous-v1').mkdir()
            (out / 'work/previous-v2').mkdir()
            (out / 'title.txt').write_text('Demo\n')
            (out / 'Demo.mp4').write_bytes(b'video')
            source = tmp / 'source.mp4'
            source.write_bytes(b'source')
            (out / 'work/previous-v1/Demo.mp4').write_bytes(b'v1')
            (out / 'work/previous-v2/Demo.mp4').write_bytes(b'v2')
            (out / 'work/run-old/proxy.mp4').write_bytes(b'proxy')
            (out / 'work/run-new/native-timing.json').write_text('{}')
            (out / 'work/run-new/edit-plan.json').write_text('{}')
            (out / 'work/package/review.md').write_text('[timing](../run-new/native-timing.json)')
            (out / 'work/package/qa.json').write_text(json.dumps({
                'input': str(source), 'source_sha256': retention.digest(source), 'source_preserved': True,
                'output_sha256': retention.digest(out / 'Demo.mp4'),
                'native_timing': str(out / 'work/run-new/native-timing.json')}))
            plan_file = out / 'work/package/retention.json'
            plan_file.write_text(json.dumps({
                'successful_export': True, 'master_sha256': retention.digest(out / 'Demo.mp4'),
                'companion_sha256': None, 'rollback': 'work/previous-v2',
                'inputs': [str(source), 'work/run-new/edit-plan.json'], 'review_notes': ['work/package/review.md']}))
            preview = retention.finalize(out, plan_file)
            moved = {r['relative'] for r in preview['files']}
            self.assertEqual(moved, {'work/previous-v1/Demo.mp4', 'work/run-old/proxy.mp4'})
            trash = tmp / 'trash'
            trash.mkdir()
            result = retention.finalize(out, plan_file, apply=True, trash_root=trash)
            self.assertTrue(result['verified'])
            self.assertFalse((out / 'work/run-old').exists())
            self.assertTrue((out / 'work/previous-v2/Demo.mp4').exists())
            self.assertTrue((Path(result['batch']) / 'work/run-old/proxy.mp4').exists())
            self.assertTrue((out / 'work/package/retention-result.json').exists())


class SafetyRegressions(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'Windows junctions')
    def test_retention_never_enters_a_junction(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'outside').mkdir()
            (tmp / 'outside/keep.txt').write_text('outside data')
            (tmp / 'work').mkdir()
            subprocess.run(['cmd', '/c', 'mklink', '/J', str(tmp / 'work/link'), str(tmp / 'outside')],
                           check=True, capture_output=True)
            entries = list(retention.walk(tmp / 'work'))
            self.assertEqual(entries, [tmp / 'work/link'])
            self.assertTrue(retention.is_link(entries[0]))
            os.rmdir(tmp / 'work/link')  # removes the junction only
            self.assertTrue((tmp / 'outside/keep.txt').exists())

    def test_rebuild_archive_leaves_inputs_in_place(self):
        import produce
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            for name in ('recording.mp4', 'narration.wav', 'zooms.json', 'Demo.mp4'):
                (out / name).write_bytes(b'x')
            (out / 'title.txt').write_text('Demo\n')
            (out / 'work/package').mkdir(parents=True)
            (out / 'work/package/qa.json').write_text('{}')
            target = produce.archive_previous(out)
            self.assertEqual(target.name, 'previous-v1')
            for name in ('recording.mp4', 'narration.wav', 'zooms.json'):
                self.assertTrue((out / name).exists(), name)
            self.assertTrue((target / 'Demo.mp4').exists())
            self.assertTrue((target / 'work/package/qa.json').exists())
            self.assertIsNone(produce.archive_previous(Path(tmp, 'work')))


def ffmpeg_present():
    try:
        import ffmpeg_tools
        ffmpeg_tools.ffmpeg()
        ffmpeg_tools.ffprobe()
        return True
    except SystemExit:
        return False


@unittest.skipUnless(os.environ.get('MAKING_DEMO_VIDEOS_E2E', '1') != '0' and ffmpeg_present(),
                     'needs ffmpeg and ffprobe')
class EndToEnd(unittest.TestCase):
    def test_sample_video(self):
        import sample
        with tempfile.TemporaryDirectory() as tmp:
            result = sample.main([str(Path(tmp, 'run'))])
            self.assertTrue(result['passed'])
            self.assertAlmostEqual(result['duration'], 22.0, places=1)


if __name__ == '__main__':
    unittest.main()
