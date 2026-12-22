"""Employee reads over the official client's HTTP transport."""
import asyncio
import json
from uuid import uuid4

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from packages.contracts.agent_access import AGENT_PATH
from packages.contracts.agent_tools import PROTOCOL_VERSION, TOOLS

from .clock_support import freeze_clock
from .test_agent_employee_reads import DAY, NEXT_DAY, publish_paired_duty
from .test_agent_oauth import enable, tokens_for


def test_standard_client_follows_the_calendar_to_a_duty_and_colleague(h, tmp_path, monkeypatch):
    """The official client negotiates the current revision, validates each result against its output schema and
    accepts a tool failure that carries the screen's refusal as text."""
    freeze_clock(monkeypatch)
    publish_paired_duty(h)
    person, colleague, _ = h.seed["people"]
    enable(h, tmp_path)
    access = tokens_for(h)["access_token"]
    origin = h.settings.public_origin
    screen_refusal = h.client("staff").get(f"/api/people/{uuid4()}/card").json()["error"]

    async def journey():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=h.app),
            base_url=origin,
            headers={"Authorization": "Bearer " + access},
            timeout=10,
        ) as http:
            transport = streamable_http_client(origin + AGENT_PATH, http_client=http)
            async with Client(transport) as agent:
                assert agent.protocol_version == PROTOCOL_VERSION
                listing = await agent.list_tools()
                assert [tool.name for tool in listing.tools] == [tool.name for tool in TOOLS]
                schedule = await agent.call_tool("my_schedule", {"start": DAY, "end": NEXT_DAY})
                assert not schedule.is_error and schedule.structured_content is not None
                duty, = [row for row in schedule.structured_content["events"] if row["kind"] == "duty"]
                details = await agent.call_tool("get_duty", {"date": DAY, "session_id": duty["shift_id"]})
                assert not details.is_error and details.structured_content is not None
                session, = details.structured_content["shifts"]
                assert session["id"] == duty["shift_id"]
                assert {row["person_id"] for row in session["participants"]} == {person, colleague}
                card = await agent.call_tool("get_colleague", {"person_id": colleague})
                assert not card.is_error and card.structured_content is not None
                assert card.structured_content["person"]["id"] == colleague
                missing = await agent.call_tool("get_colleague", {"person_id": str(uuid4())})
                assert missing.is_error and missing.structured_content is None
                assert json.loads(missing.content[0].text)["code"] == screen_refusal["code"]

    asyncio.run(journey())
