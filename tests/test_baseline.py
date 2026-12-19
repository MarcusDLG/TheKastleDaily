from pathlib import Path

import pytest
import yaml

from app.pilot import PENDING_SOURCES, PILOT_SOURCES

ROOT = Path(__file__).resolve().parents[1]


def test_editorial_baseline():
    config = yaml.safe_load((ROOT / 'config/editorial.yaml').read_text())
    assert config['target_articles'] == 15
    assert config['weights'] == dict(motorsport=15, sim_racing=10,
                                     technology_ai=13, software_engineering=10,
                                     maker_fabrication=12, radio_comms=6,
                                     space=6, culinary=5, visual_craft=4,
                                     homelab=5, life_systems=4, sports=10)
    assert sum(config['weights'].values()) == 100
    assert config['social_video_sources'] == ['youtube']
    assert config['timezone'] == 'America/New_York'


def test_pilot_sources_use_configured_categories():
    config = yaml.safe_load((ROOT / 'config/editorial.yaml').read_text())
    categories = set(config['weights'])
    for _publisher, _endpoint, category, _note in PILOT_SOURCES + PENDING_SOURCES:
        assert category in categories


def test_requested_team_sports_feeds_are_registered():
    sources = {
        publisher: (endpoint, category)
        for publisher, endpoint, category, _note in PILOT_SOURCES
    }
    expected = {
        'Russian Machine Never Breaks': (
            'https://russianmachineneverbreaks.com/feed/'
        ),
        'Texas Longhorns Football': (
            'https://texaslonghorns.com/api/v2/rss/xml?path=football'
        ),
        'Bavarian Football Works': (
            'https://www.bavarianfootballworks.com/rss/index.xml'
        ),
        'Buffalo Rumblings': (
            'https://www.buffalorumblings.com/rss/index.xml'
        ),
        'Big Cat Country': (
            'https://www.bigcatcountry.com/rss/index.xml'
        ),
    }
    for publisher, endpoint in expected.items():
        assert sources[publisher] == (endpoint, 'sports')
    assert expected['Russian Machine Never Breaks'].endswith('/feed/')


def test_worker_isolation():
    compose = yaml.safe_load((ROOT / 'compose.yaml').read_text())
    assert set(compose['services']) <= {'worker', 'admin'}
    worker = compose['services']['worker']
    assert not worker.get('ports')
    assert worker['read_only'] is True
    assert worker['cap_drop'] == ['ALL']
    assert 'no-new-privileges:true' in worker['security_opt']
    assert worker.get('privileged') is not True
    assert compose.get('networks') is None


def test_admin_service_exposure():
    """The opt-in admin service hardens like the worker and may only
    publish on the host loopback — never a routable address."""
    compose = yaml.safe_load((ROOT / 'compose.yaml').read_text())
    admin = compose['services'].get('admin')
    if admin is None:
        pytest.skip('admin service not defined')
    assert 'admin' in admin.get('profiles', [])
    assert admin['read_only'] is True
    assert admin['cap_drop'] == ['ALL']
    assert 'no-new-privileges:true' in admin['security_opt']
    for mapping in admin.get('ports', []):
        assert str(mapping).startswith('127.0.0.1:')


def test_worker_passes_operations_alert_recipient():
    compose = yaml.safe_load((ROOT / 'compose.yaml').read_text())
    environment = compose['services']['worker']['environment']
    assert environment['ALERT_EMAIL'] == '${ALERT_EMAIL:-}'
