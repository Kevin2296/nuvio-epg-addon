from datetime import datetime, timedelta, timezone
import gzip
import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

import addon

NOW = datetime(2026, 11, 3, 10, 0, tzinfo=timezone.utc)


def feed(count=1):
    root = ET.Element('tv')
    for i in range(count):
        cid = 'station/' + str(i) + '.nl'
        ch = ET.SubElement(root, 'channel', id=cid)
        ET.SubElement(ch, 'display-name').text = 'Station ' + str(i)
        ET.SubElement(ch, 'icon', src='https://secret.invalid/logo?password=do-not-publish')
        for hour in (-2, 0, 1, 24):
            start = NOW + timedelta(hours=hour)
            end = start + timedelta(hours=1)
            p = ET.SubElement(root, 'programme', channel=cid,
                              start=start.strftime('%Y%m%d%H%M%S +0000'),
                              stop=end.strftime('%Y%m%d%H%M%S +0000'))
            ET.SubElement(p, 'title').text = 'Programme ' + str(hour)
            ET.SubElement(p, 'desc').text = 'private provider URL must not pass through'
    return ET.tostring(root)


class AddonTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.temp.cleanup)
        self.output = Path(self.temp.name) / 'public'

    def read(self, path):
        return json.loads((self.output / path).read_text(encoding='utf-8'))

    def test_manifest_and_nuvio_compatible_catalog(self):
        report = addon.build(self.output, {'NL': gzip.compress(feed())}, NOW)
        manifest = self.read('manifest.json')
        self.assertEqual(manifest['resources'], ['catalog', 'meta', 'stream'])
        self.assertTrue(manifest['behaviorHints']['epgProvider'])
        self.assertEqual(manifest['catalogs'][0]['id'], 'nl')
        self.assertEqual(report['regions']['NL']['channels_with_schedule'], 1)
        catalog = self.read('catalog/tv/nl.json')['metas']
        self.assertEqual(len(catalog), 1)
        self.assertIn('Programme 0', catalog[0]['description'])
        cid = catalog[0]['id']
        self.assertNotIn('/', cid)
        meta = self.read('meta/tv/' + cid + '.json')['meta']
        self.assertEqual(len(meta['videos']), 3)
        self.assertEqual(meta['videos'][0]['startTime'], '2026-11-03T10:00:00Z')
        self.assertEqual(self.read('stream/tv/' + cid + '.json'), {'streams': []})

    def test_no_remote_urls_or_provider_extensions_leak(self):
        addon.build(self.output, {'NL': feed()}, NOW)
        raw = b'\n'.join(p.read_bytes() for p in self.output.rglob('*') if p.is_file())
        self.assertNotIn(b'secret.invalid', raw)
        self.assertNotIn(b'do-not-publish', raw)
        xml = gzip.decompress((self.output / 'epg/nl.xml.gz').read_bytes())
        self.assertNotIn(b'private provider', xml)
        root = ET.fromstring(xml)
        self.assertEqual(root.find('channel').get('id'), 'station/0.nl')
        self.assertEqual(len(root.findall('programme')), 3)

    def test_short_page_ends_at_actual_count_and_date_orders_work(self):
        addon.build(self.output, {'NL': feed(101)}, NOW)
        self.assertEqual(len(self.read('catalog/tv/nl.json')['metas']), 100)
        self.assertEqual(len(self.read('catalog/tv/nl/skip=100.json')['metas']), 1)
        self.assertEqual(self.read('catalog/tv/nl/skip=101.json')['metas'], [])
        self.assertEqual(self.read('catalog/tv/nl/skip=200.json')['metas'], [])
        left = self.read('catalog/tv/nl/date=2026-11-03&skip=100.json')
        right = self.read('catalog/tv/nl/skip=100&date=2026-11-03.json')
        self.assertEqual(left, right)
        self.assertEqual(len(left['metasDetailed'][0]['videos']), 2)
        self.assertEqual(self.read('catalog/tv/nl/date=2026-11-03&skip=101.json')['metasDetailed'], [])

    def test_country_ids_do_not_collide(self):
        self.assertNotEqual(addon.channel_id('NL', 'same'), addon.channel_id('BE', 'same'))
        self.assertEqual(addon.channel_id('NL', 'same'), addon.channel_id('NL', 'same'))

    def test_expired_invalid_and_overlapping_programmes_are_not_kept(self):
        root = ET.fromstring(feed())
        duplicate = ET.fromstring(ET.tostring(root.findall('programme')[1]))
        root.append(duplicate)
        bad = ET.SubElement(root, 'programme', channel='station/0.nl', start='invalid', stop='invalid')
        ET.SubElement(bad, 'title').text = 'Bad'
        parsed, report = addon.parse(ET.tostring(root), NOW)
        self.assertEqual(len(parsed['station/0.nl']['programmes']), 3)
        self.assertEqual(report['invalid_programmes'], 1)

    def test_unsafe_and_oversized_xml_are_rejected(self):
        for raw in (b'<!DOCTYPE tv [<!ENTITY x "bad">]><tv/>', b'<tv>\x00</tv>', b'<other/>'):
            with self.assertRaises(ValueError): addon.parse(raw, NOW)
        with patch.object(addon, 'MAX_XML', 20):
            with self.assertRaises(ValueError): addon.parse(gzip.compress(feed()), NOW)

    def test_timezone_conversion_and_missing_offset(self):
        self.assertEqual(addon.timestamp('202611031100 +0100'), NOW)
        with self.assertRaises(ValueError): addon.timestamp('20261103110000')

    def test_standard_xmltv_dtd_is_ignored_without_network_resolution(self):
        raw = b'<!DOCTYPE tv SYSTEM "xmltv.dtd">' + feed()
        parsed, _ = addon.parse(raw, NOW)
        self.assertEqual(len(parsed), 1)
        with self.assertRaises(ValueError):
            addon.parse(b'<!DOCTYPE tv SYSTEM "https://example.invalid/remote.dtd">' + feed(), NOW)

    def test_timezone_database_failure_is_labelled_utc(self):
        with patch.object(addon, 'ZoneInfo', side_effect=addon.ZoneInfoNotFoundError('missing')):
            result = addon.description('NL', [(NOW, NOW + timedelta(hours=1), 'Test')], NOW)
        self.assertIn('Tijden hieronder: UTC.', result)
        self.assertIn('10:00', result)

    def test_combined_guide_deduplicates_ids_without_changing_channel_identity(self):
        report = addon.build(self.output, {'NL': feed(), 'BE': feed()}, NOW)
        root = ET.fromstring(gzip.decompress((self.output / 'epg/all.xml.gz').read_bytes()))
        self.assertEqual(len(root.findall('channel')), 1)
        self.assertEqual(report['duplicate_xmltv_ids_first_source_wins'], 1)

    def test_expired_country_reported_without_failing_other_regions(self):
        custom_regions = {'NL': addon.REGIONS['NL'], 'ES': addon.REGIONS['ES']}
        expired_root = ET.fromstring(feed())
        for programme in expired_root.findall('programme'):
            programme.set('start', '20260101090000 +0000')
            programme.set('stop', '20260101100000 +0000')
        expired = gzip.compress(ET.tostring(expired_root))
        def fake_fetch(url):
            if 'ES1' in url or url.endswith('/epg/es.xml.gz'):
                return expired
            return gzip.compress(feed())
        with patch.object(addon, 'REGIONS', custom_regions), patch.object(
            addon, 'fetch', side_effect=fake_fetch
        ):
            report = addon.generate(self.output, NOW)
        self.assertEqual(report['source_status']['ES'], 'no-current-programmes')
        self.assertEqual(report['source_status']['NL'], 'fresh')
        self.assertEqual(report['international_regions_available'], 1)
        self.assertTrue((self.output / 'epg/nl.xml.gz').exists())
        self.assertFalse((self.output / 'epg/es.xml.gz').exists())

    def test_weak_country_keeps_previous_guide_without_blocking_others(self):
        custom_regions = {'NL': addon.REGIONS['NL'], 'ES': addon.REGIONS['ES']}
        previous = {'regions': {'ES': {'channels_with_schedule': 100, 'channels_on_air_now': 90},
                                'NL': {'channels_with_schedule': 1, 'channels_on_air_now': 1}}}
        fetched = []
        def fake_fetch(url):
            fetched.append(url)
            return gzip.compress(feed())
        with patch.object(addon, 'REGIONS', custom_regions), patch.object(
            addon, 'fetch', side_effect=fake_fetch
        ):
            report = addon.generate(self.output, NOW, previous_report=previous)
        self.assertEqual(report['source_status']['NL'], 'fresh')
        self.assertEqual(report['source_status']['ES'], 'previous-public-snapshot (quality gate)')
        self.assertIn('ES', report['quality_gate_fallbacks'])
        self.assertTrue(any(url.endswith('/epg/es.xml.gz') for url in fetched))
        self.assertTrue((self.output / 'epg/nl.xml.gz').exists())
        self.assertTrue((self.output / 'epg/es.xml.gz').exists())

    def test_all_source_failure_does_not_create_published_output(self):
        with patch.object(addon, 'fetch', side_effect=ValueError('do not log secret URL')):
            with self.assertRaises(ValueError): addon.generate(self.output, NOW)
        self.assertFalse((self.output / 'manifest.json').exists())


    def test_fourteen_day_window_preserves_real_metadata_without_inventing_shows(self):
        root = ET.fromstring(feed())
        current = root.findall('programme')[1]
        current.find('desc').text = 'A factual show summary from the source.'
        ET.SubElement(current, 'category').text = 'Documentary'
        ET.SubElement(current, 'sub-title').text = 'Episode subtitle'
        ET.SubElement(current, 'episode-num', system='onscreen').text = 'S1 E2'
        later = NOW + timedelta(days=10)
        for when, title in ((later, 'Day ten'), (NOW + timedelta(days=15), 'Too far')):
            p = ET.SubElement(root, 'programme', channel='station/0.nl',
                              start=when.strftime('%Y%m%d%H%M%S +0000'),
                              stop=(when + timedelta(hours=1)).strftime('%Y%m%d%H%M%S +0000'))
            ET.SubElement(p, 'title').text = title
        report = addon.build(self.output, {'NL': ET.tostring(root)}, NOW)
        xml = gzip.decompress((self.output / 'epg/nl.xml.gz').read_bytes())
        doc = ET.fromstring(xml)
        titles = [p.findtext('title') for p in doc.findall('programme')]
        self.assertIn('Day ten', titles)
        self.assertNotIn('Too far', titles)
        self.assertEqual(doc.findall('programme')[0].findtext('desc'),
                         'A factual show summary from the source.')
        self.assertEqual(doc.findall('programme')[0].findtext('category'), 'Documentary')
        self.assertEqual(doc.findall('programme')[0].findtext('episode-num'), 'S1 E2')
        self.assertEqual(report['window_days'], 14)
        self.assertEqual(report['regions']['NL']['channels_with_descriptions'], 1)

    def test_international_country_is_xmltv_only_not_massive_addon_catalog(self):
        report = addon.build(self.output, {'NL': feed(), 'ES': feed()}, NOW)
        self.assertTrue((self.output / 'epg/es.xml.gz').exists())
        self.assertFalse((self.output / 'catalog/tv/es.json').exists())
        manifest = self.read('manifest.json')
        self.assertNotIn('es', [x['id'] for x in manifest['catalogs']])
        self.assertIn('ES', report['extended_xmltv_only'])
        self.assertEqual(report['combined_channels'], 1)
        self.assertTrue((self.output / 'epg/world.xml.gz').exists())
        self.assertIn('ES', self.read('epg/index.json')['regions'])

    def test_oversized_world_export_does_not_remove_other_downloads(self):
        regions = {'NL': feed(), 'PL': feed(), 'DE': feed(), 'ES': feed()}
        with patch.object(addon, 'MAX_WORLD_PUBLISH_BYTES', 1):
            report = addon.build(self.output, regions, NOW)
        self.assertFalse((self.output / 'epg/world.xml.gz').exists())
        self.assertTrue((self.output / 'manifest.json').is_file())
        index = json.loads((self.output / 'epg/index.json').read_text())
        self.assertIsNone(index['world'])
        self.assertFalse(index['world_status']['available'])
        self.assertEqual(index['world_status']['reason'], 'publish_size_limit')
        self.assertEqual(report['worldwide_publication'], index['world_status'])
        self.assertEqual({part['region'] for part in index['world_parts']}, set(regions))
        self.assertEqual(index['world_parts_mode'], 'regional')
        for part in index['world_parts']:
            self.assertEqual(part['url'], index['regions'][part['region']]['url'])
        self.assertTrue(index['legacy'].endswith('/epg/all.xml.gz'))
        for name in ('nl', 'pl', 'de', 'es', 'all'):
            with gzip.open(self.output / 'epg' / f'{name}.xml.gz', 'rb') as f:
                self.assertIsNotNone(ET.parse(f).getroot().find('programme'))

    def test_worldwide_preserves_unique_international_ids(self):
        root = ET.fromstring(feed())
        root.find('channel').set('id', 'station.es')
        for programme in root.findall('programme'):
            programme.set('channel', 'station.es')
        report = addon.build(self.output, {'NL': feed(), 'ES': ET.tostring(root)}, NOW)
        world = ET.fromstring(gzip.decompress((self.output / 'epg/world.xml.gz').read_bytes()))
        self.assertEqual({c.get('id') for c in world.findall('channel')}, {'station/0.nl', 'station.es'})
        self.assertEqual(report['worldwide_channels'], 2)
        index = json.loads((self.output / 'epg/index.json').read_text())
        self.assertTrue(index['world'].endswith('/epg/world.xml.gz'))
        self.assertTrue(index['world_status']['available'])

    def test_discovery_only_accepts_regional_filenames(self):
        html = '<a href="epg_ripper_NL1.xml.gz">NL</a><a href="epg_ripper_NL2.xml.gz">NL2</a><a href="epg_ripper_GB1.xml.gz">GB</a><a href="epg_ripper_ALL_SOURCES.xml.gz">all</a><a href="epg_ripper_PL1.xml.gz?token=x">bad</a>'
        self.assertEqual(addon.discover_links(html, addon.SHARE_FILE),
                         {'NL': ['epg_ripper_NL1.xml.gz', 'epg_ripper_NL2.xml.gz'],
                          'UK': ['epg_ripper_GB1.xml.gz']})

    def test_discovery_failure_keeps_configured_regions(self):
        with patch.object(addon, 'fetch_index', side_effect=OSError):
            plan = addon.discover_sources()
        self.assertIn('NL', plan)
        self.assertIn('PL', plan)

    def test_history_retains_only_completed_broadcasts(self):
        current = addon.parse(feed(), NOW)
        previous = addon.parse(feed(), NOW, history_days=7)
        merged, counts = addon.retain_history(current, previous, NOW)
        self.assertEqual(len(merged['station/0.nl']['programmes']), 4)
        self.assertEqual(counts['historical_programmes_added'], 1)

    def test_publication_gate_rejects_lost_country_or_current_coverage(self):
        old = {'regions': {'NL': {'channels_with_schedule': 100, 'channels_on_air_now': 90}}}
        with self.assertRaises(ValueError):
            addon.publication_gate({'regions': {}}, old)
        with self.assertRaises(ValueError):
            addon.publication_gate({'regions': {'NL': {'channels_with_schedule': 100, 'channels_on_air_now': 50}}}, old)
        addon.publication_gate({'regions': {'NL': {'channels_with_schedule': 90, 'channels_on_air_now': 85}}}, old)

    def test_sbs_abbreviation_only_when_unambiguous_in_dutch_feed(self):
        root = ET.fromstring(feed())
        root.find('channel').find('display-name').text = 'SBS 6'
        addon.build(self.output, {'NL': ET.tostring(root)}, NOW)
        xml = ET.fromstring(gzip.decompress((self.output / 'epg/nl.xml.gz').read_bytes()))
        self.assertEqual([x.text for x in xml.find('channel').findall('display-name')],
                         ['SBS 6', 'SBS'])

    def test_duplicate_timeslot_keeps_richer_description(self):
        root = ET.fromstring(feed())
        with_description = root.findall('programme')[1]
        with_description.find('desc').text = 'Detailed synopsis'
        without_description = ET.fromstring(ET.tostring(with_description))
        without_description.find('desc').text = ''
        root.insert(list(root).index(with_description), without_description)
        parsed, quality = addon.parse(ET.tostring(root), NOW)
        shows = parsed['station/0.nl']['programmes']
        self.assertEqual(len(shows), 3)
        self.assertEqual(shows[0][3], 'Detailed synopsis')
        self.assertEqual(quality['channels_with_descriptions'], 1)

    def test_sensitive_description_is_dropped(self):
        root = ET.fromstring(feed())
        for p in root.findall('programme'):
            ET.SubElement(p, 'desc').text = 'https://private.invalid/?token=secret'
        addon.build(self.output, {'NL': ET.tostring(root)}, NOW)
        xml = gzip.decompress((self.output / 'epg/nl.xml.gz').read_bytes())
        self.assertNotIn(b'private.invalid', xml)
        self.assertNotIn(b'token=secret', xml)



if __name__ == '__main__':
    unittest.main()
