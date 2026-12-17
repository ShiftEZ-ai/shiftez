"""Issue 1269: a deployment whose open tabs still run the previous web bundle names that bundle's storage prefix
(ROTA_LEGACY_CLIENT_PREFIX). The page then reads and writes browser state under it too (storage_names.ts), served as a
meta tag (no inline script). Unset, the page is the built file as is. The prefix here is synthetic."""
from dataclasses import replace

from fastapi.testclient import TestClient
import pytest

from apps.api import main

SHELL = '<!doctype html><html><head><title>Synthetic shell</title></head><body></body></html>'
META = '<meta name="rota-legacy-client-prefix" content="prior_app">'


def test_the_prefix_comes_from_the_environment_and_is_unset_by_default(monkeypatch):
    monkeypatch.delenv('ROTA_LEGACY_CLIENT_PREFIX', raising=False)
    assert main.Settings.from_env().legacy_client_prefix == ''
    monkeypatch.setenv('ROTA_LEGACY_CLIENT_PREFIX', ' prior_app ')
    assert main.Settings.from_env().legacy_client_prefix == 'prior_app'


@pytest.mark.parametrize('prefix', ['rota', 'p', 'Prior', '1prior', 'prior.app', 'prior app', 'prior"app', 'p' * 33])
def test_only_a_safe_prefix_other_than_the_neutral_one_is_accepted(h, prefix):
    with pytest.raises(RuntimeError, match='ROTA_LEGACY_CLIENT_PREFIX'):
        replace(h.settings, legacy_client_prefix=prefix).check()


@pytest.mark.parametrize('prefix', ['prior_app', 'pa', 'prior-app2', 'p' * 32])
def test_a_safe_prefix_passes(h, prefix):
    replace(h.settings, legacy_client_prefix=prefix).check()


@pytest.mark.parametrize('prefix,meta', [('', ''), ('prior_app', META)], ids=['unset', 'transition'])
def test_every_app_page_carries_the_prefix_only_when_it_is_set(h, tmp_path, monkeypatch, prefix, meta):
    web = tmp_path / 'web'
    web.mkdir()
    (web / 'index.html').write_text(SHELL, encoding='utf-8')
    monkeypatch.setattr(main, 'WEB', web)
    app = main.create_app(replace(h.settings, legacy_client_prefix=prefix), engine=h.app.state.engine)
    with TestClient(app, base_url=h.settings.public_origin) as client:
        for path in ('/', '/invite/synthetic-token'):
            page = client.get(path)
            assert page.status_code == 200 and page.headers['content-type'].startswith('text/html')
            assert page.text == SHELL.replace('</head>', meta + '</head>')
            assert page.headers['cache-control'] == 'no-store'
