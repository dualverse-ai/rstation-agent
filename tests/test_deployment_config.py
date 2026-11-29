import pytest

import controller_upgrade
import fresh_approval
import gemini_failed_claim_permit
import gemini_saved_approval


@pytest.mark.parametrize('setting', [None, 'relative', 'writable', 'symlink'])
@pytest.mark.parametrize('store', ['upgrade', 'fresh', 'saved', 'claim'])
def test_protected_store_rejects_unsafe_configuration(tmp_path, monkeypatch, setting, store):
    writable = tmp_path / 'writable'
    writable.mkdir(mode=0o777)
    writable.chmod(0o777)
    link = tmp_path / 'link'
    link.symlink_to(writable, target_is_directory=True)
    directory = {'writable': writable, 'symlink': link}.get(setting, setting)
    if store == 'upgrade':
        monkeypatch.setattr(controller_upgrade, 'STORE', directory)
        open_store = controller_upgrade.protected_directory()
    elif store == 'fresh':
        open_store = fresh_approval.approval_directory(directory)
    elif store == 'saved':
        open_store = gemini_saved_approval.approval_directory(directory)
    else:
        open_store = gemini_failed_claim_permit.trusted_directory(directory)
    with pytest.raises((ValueError, OSError)), open_store:
        pytest.fail('unsafe store opened')


def test_fresh_reader_uses_explicit_directory_without_changing_issuer(tmp_path, monkeypatch):
    monkeypatch.setattr(fresh_approval, 'APPROVALS', None)
    visited = []

    def open_directory(directory):
        visited.append(directory)
        raise ValueError('unavailable store')

    request_id = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
    monkeypatch.setattr(fresh_approval, 'approval_directory', open_directory)
    monkeypatch.setattr(fresh_approval.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(fresh_approval, 'valid_request', lambda request: True)
    assert fresh_approval.approved(request_id, directory=tmp_path) is None
    with pytest.raises(ValueError, match='unavailable store'):
        fresh_approval.issue({'id': request_id})
    assert visited == [tmp_path, None]
