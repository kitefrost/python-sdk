"""The generated lore-bible POST sends its ``verify`` query.

Dialogue card G13 generator follow-up (2026-12-08): docs/design/concepts/
game-narrative-dialogue-flow-editor/design/customer-client-contracts-gn-review-2026.md
"""

import httpx
import pytest
from kitefrost_core import KiteFrostCore
from kitefrost_game_narrative import GameNarrativeClient


@pytest.mark.parametrize(("verify", "sent"), [(True, b"verify=true"), (False, b"verify=false")])
def test_generate_lore_bible_sends_verify(verify, sent):
    seen = []

    def server(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    with KiteFrostCore(
        api_key="test",
        http_client=httpx.Client(
            base_url="https://api.kitefrost.ai", transport=httpx.MockTransport(server)
        ),
    ) as core:
        lore_bible = GameNarrativeClient(core).lore_bible
        assert lore_bible.generate_lore_bible("p1", {"verify": verify}) == {"ok": True}
    assert seen[0].method == "POST"
    assert seen[0].url.path == "/v1/projects/p1/game-narrative/lore-bible/generate"
    assert seen[0].url.query == sent


def test_generate_lore_bible_without_params_sends_no_query():
    seen = []

    def server(request):
        seen.append(request)
        return httpx.Response(200, json={})

    with KiteFrostCore(
        api_key="test",
        http_client=httpx.Client(
            base_url="https://api.kitefrost.ai", transport=httpx.MockTransport(server)
        ),
    ) as core:
        GameNarrativeClient(core).lore_bible.generate_lore_bible("p1")
    assert seen[0].url.query == b""
