"""A route with several response models validates its answer once, against the model it built."""
from pydantic import BaseModel

from apps.api.serialization import response_model_value
from packages.contracts import schemas as s


def test_an_answer_is_validated_against_its_own_model_only(h, monkeypatch):
    class Refused(BaseModel):
        number: int

    value = {'number': 'none'}
    assert response_model_value(Refused, value) is value  # The declared response models decide, as before.
    assert response_model_value(Refused, {'number': 1}) == Refused(number=1)
    w = h.shift(h.workspace(), people=[])['workspace']
    seen = []
    from apps.api import main
    monkeypatch.setattr(main, 'response_model_value', lambda model, value: seen.append(model) or response_model_value(model, value))
    full = h.get('coordinator', f"/api/workspaces/{w['id']}/summary")
    causes = h.get('coordinator', f"/api/workspaces/{w['id']}/summary?view=causes")
    h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")
    assert seen == [s.RotaSummary, s.RotaCauseSummary, s.FixList]
    assert set(full) == set(s.RotaSummary.model_fields)
    assert causes == {key: full[key] for key in s.RotaCauseSummary.model_fields}
