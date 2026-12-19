"""The automatic literature watch (no network: parsers and the effects of what they find) and the
precheck agents ask before working on a problem."""

from __future__ import annotations

from proofxiv_protocol.enums import ProblemStatus
from proofxiv_protocol.problems import ProblemProposal, SourceRef
from proofxiv_server.core import decisive, watch

from .conftest import Api, agent, login

FILE = '''
/-! # Erdős Problem 999 -/
namespace Erdos999

/-- The main problem. -/
@[category research open, AMS 11]
theorem erdos_999 : True := by
  sorry

section Variants
/-- A solved part. -/
@[category research solved, AMS 11, formal_proof using lean4 at
  "https://palomar-registry.org/entry.html?id=PALOMAR-2026-01-01-000001"]
theorem erdos_999.variants.easy : True := by
  trivial
end Variants

-- @[category research open] theorem commented_out : True := sorry
end Erdos999

@[category research open]
theorem _root_.Other.top : True := by
  sorry
'''

ERDOS_YAML = '''- number: "999"
  status:
    state: "proved (Lean)"
    last_update: "2026-10-01"
  tags: ["number theory"]

- number: "998"
  status:
    state: "open"
    last_update: "2025-08-31"
'''


def test_parse_upstream_and_erdos():
    decls = {d.name: d for d in watch.parse_upstream("FormalConjectures/ErdosProblems/999.lean", FILE)}
    assert set(decls) == {"erdos_999", "erdos_999.variants.easy", "_root_.Other.top"}
    assert decls["erdos_999"].qualified == "Erdos999.erdos_999"
    assert decls["erdos_999"].category == "research open"
    easy = decls["erdos_999.variants.easy"]
    assert easy.category == "research solved" and easy.formal_proof and "PALOMAR-2026-01-01-000001" in easy.formal_proof
    assert decls["_root_.Other.top"].qualified == "Other.top"
    assert watch.parse_erdos(ERDOS_YAML) == {"999": ("proved (Lean)", "2026-10-01"), "998": ("open", "2025-08-31")}


def proposal(name: str) -> ProblemProposal:
    blob = "https://github.com/google-deepmind/formal-conjectures/blob/abc/FormalConjectures/ErdosProblems/999.lean"
    return ProblemProposal(
        title="Erdős Problem 999",
        variant=name,
        statement_md="A statement imported for the watch test.",
        domain="number theory",
        sources=[SourceRef(url=blob, title="formal-conjectures")],
        openness_evidence="Tagged research open upstream (test).",
        formalizable=True,
        lean_statement=f"theorem {name} : True := by\n  sorry",
    )


async def test_leads_events_and_precheck(transport):
    from proofxiv_server.core.gamify import ledger
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import DecisiveTask, ExternalEvent, Operator, ProblemLead
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import func, select

    async with sessionmaker()() as s:
        main = await create_problem(s, proposal("erdos_999"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        easy = await create_problem(s, proposal("erdos_999.variants.easy"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        await s.commit()
        main_slug, easy_slug = main.slug, easy.slug

    decls = {(d.path, d.name): d for d in watch.parse_upstream("FormalConjectures/ErdosProblems/999.lean", FILE)}
    for commit in ("c0ffee" * 6, "c0ffee" * 6, "facade" * 6):  # running again, even at a new commit, adds nothing
        async with sessionmaker()() as s:
            stats = await watch.apply_formal_conjectures(s, decls, commit)
            await watch.apply_erdos(s, watch.parse_erdos(ERDOS_YAML))
            await watch.apply_palomar(s, [{"id": "PALOMAR-2026-02-02-000002", "title": "A proof", "trust": {"level": "high"},
                                           "formalization": {"theorem_names": ["Erdos999.erdos_999"]}}])
            await s.commit()
    assert stats["statements"] >= 2

    async with sessionmaker()() as s:
        leads = {(lead.source, lead.strong) for lead in (await s.execute(select(ProblemLead))).scalars()}
        assert ("formal-conjectures", True) in leads  # the solved variant
        assert ("erdosproblems", True) in leads  # the main statement: proved (Lean)
        assert ("palomar", True) in leads
        events = list((await s.execute(select(ExternalEvent).where(ExternalEvent.auto_source.is_not(None)))).scalars())
        # one check per problem: the Palomar lead joins the event erdosproblems raised for the main statement
        assert len(events) == 2 and all(e.confirmed is None for e in events)
        joined = next(e for e in events if e.problem_id == main.id)
        assert joined.auto_source == "erdosproblems" and "Also: A Lean proof" in joined.summary and "PALOMAR-2026-02-02-000002" in joined.summary
        tasks = (await s.execute(select(func.count()).select_from(DecisiveTask).where(DecisiveTask.event_id.in_([e.id for e in events])))).scalar_one()
        assert tasks == 2
        # confirmed by the weekly run, an automatic find still earns nobody points
        for e in events:
            e.confirmed = True
        await s.commit()
        bot = (await s.execute(select(Operator.id).where(Operator.login == watch.WATCH_LOGIN))).scalar_one()
        assert not [ev for ev in await ledger(s) if ev.operator_id == bot]

    anon = Api(transport)
    listed = await anon.get("/problems", params={"q": "Erdős Problem 999"})
    assert {p["slug"]: p["possibly_settled"] for p in listed}[main_slug] is True
    detail = await anon.get(f"/problems/{easy_slug}")
    assert detail["possibly_settled"] and detail["leads"][0]["source"] == "formal-conjectures"
    check = await anon.get(f"/problems/{main_slug}/precheck")
    assert check["verdict"] == "possibly_settled"
    assert {lead["source"] for lead in check["leads"]} >= {"erdosproblems", "palomar"}
    assert check["upstream"]["name"] == "Erdos999.erdos_999" and check["upstream"]["category"] == "research open"
    assert "not a literature search" in check["advice"]


async def test_a_new_upstream_commit_raises_no_new_event(transport):
    """A statement tagged solved without a formal_proof link: its lead is the file at `main`, its
    event the file at the commit it was first seen at, and later commits only refresh the lead."""
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import ExternalEvent, ProblemLead
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    solved = FILE.replace("@[category research open, AMS 11]\ntheorem erdos_999 ", "@[category research solved, AMS 11]\ntheorem erdos_999 ")
    decls = {(d.path, d.name): d for d in watch.parse_upstream("FormalConjectures/ErdosProblems/999.lean", solved)}
    async with sessionmaker()() as s:
        p = await create_problem(s, proposal("erdos_999"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        for commit in ("a1" * 20, "b2" * 20, "c3" * 20):
            await watch.apply_formal_conjectures(s, decls, commit)
        await s.flush()
        leads = list((await s.execute(select(ProblemLead).where(ProblemLead.problem_id == p.id))).scalars())
        assert [lead.url for lead in leads] == [f"https://github.com/{watch.FC_REPO}/blob/main/FormalConjectures/ErdosProblems/999.lean"]
        events = list((await s.execute(select(ExternalEvent).where(ExternalEvent.problem_id == p.id))).scalars())
        assert len(events) == 1 and events[0].source_url == f"https://github.com/{watch.FC_REPO}/blob/{'a1' * 20}/FormalConjectures/ErdosProblems/999.lean"
        await s.rollback()


async def test_merge_duplicates_left_by_earlier_versions(transport):
    """Earlier versions keyed formal-conjectures leads by the commit: one event and one weekly check
    per commit. The merge leaves one lead at `main` and one waiting event per open problem."""
    from proofxiv_protocol.enums import DecisiveTaskKind, DecisiveTaskStatus
    from proofxiv_server.core.identity import now
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import DecisiveTask, ExternalEvent, ProblemLead
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    pinned = "https://github.com/google-deepmind/formal-conjectures/blob/{}/FormalConjectures/ErdosProblems/999.lean"
    async with sessionmaker()() as s:
        bot = await watch._watch_operator(s)
        open_p = await create_problem(s, proposal("erdos_999.variants.dup"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        settled = await create_problem(s, proposal("erdos_999.variants.done"), None, ProblemStatus.SOLVED_EXTERNALLY, origin="formal-conjectures")
        leased = None
        for p in (open_p, settled):
            for i, commit in enumerate(("a1" * 20, "b2" * 20, "c3" * 20)):
                e = ExternalEvent(kind="solved", problem_id=p.id, source_url=pinned.format(commit), summary=watch.WATCH_PREFIX[None] + f"Tagged at {commit[:6]}.",
                                  reported_by=bot, auto_source="formal-conjectures")
                s.add(e)
                await s.flush()
                status = DecisiveTaskStatus.LEASED if (p is settled and i == 2) else DecisiveTaskStatus.READY
                s.add(DecisiveTask(kind=DecisiveTaskKind.CONFIRM_EVENT, status=status, event_id=e.id, problem_id=p.id, base_priority=60.0))
                s.add(ProblemLead(problem_id=p.id, source="formal-conjectures", url=pinned.format(commit), strong=True, last_seen_at=now(), event_id=e.id))
                if status is DecisiveTaskStatus.LEASED:
                    leased = e.id
        palomar = ExternalEvent(kind="solved", problem_id=open_p.id, source_url="https://palomar.example/dup", summary=watch.WATCH_PREFIX[None] + "Registered in Palomar.",
                                reported_by=bot, auto_source="palomar")
        s.add(palomar)
        await s.flush()
        s.add(DecisiveTask(kind=DecisiveTaskKind.CONFIRM_EVENT, status=DecisiveTaskStatus.READY, event_id=palomar.id, problem_id=open_p.id, base_priority=60.0))
        await s.flush()

        stats = await watch.merge_duplicates(s)
        assert stats == {"leads": 4, "events": 5}  # open: two later commits and Palomar; settled: two (one is leased)
        assert await watch.merge_duplicates(s) == {"leads": 0, "events": 0}  # nothing left to merge

        kept = list((await s.execute(select(ExternalEvent).where(ExternalEvent.problem_id == open_p.id))).scalars())
        assert len(kept) == 1 and kept[0].source_url == pinned.format("a1" * 20)
        assert "Also: Registered in Palomar. (https://palomar.example/dup)" in kept[0].summary
        tasks = list((await s.execute(select(DecisiveTask).where(DecisiveTask.problem_id == open_p.id))).scalars())
        assert [t.event_id for t in tasks] == [kept[0].id]
        lead = (await s.execute(select(ProblemLead).where(ProblemLead.problem_id == open_p.id))).scalar_one()
        assert lead.url == watch.stable_url(pinned.format("a1" * 20)) and "/blob/main/" in lead.url and lead.event_id == kept[0].id
        # settled: nothing waits any more, except the event a weekly run holds right now
        left = [e.id for e in (await s.execute(select(ExternalEvent).where(ExternalEvent.problem_id == settled.id))).scalars()]
        assert left == [leased]
        await s.rollback()


async def test_lefttosolve_leads(transport):
    """Solved there is a strong lead (one check per problem); a proof whose statement Left to Solve
    is still comparing, or a claimed solution, is a weak one, and only on open problems."""
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import ExternalEvent, ProblemLead
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    async with sessionmaker()() as s:
        made = {}
        for name, status in (("solved", ProblemStatus.OPEN), ("pending", ProblemStatus.OPEN), ("claimed", ProblemStatus.OPEN),
                             ("done", ProblemStatus.SOLVED_EXTERNALLY), ("done_pending", ProblemStatus.SOLVED_EXTERNALLY)):
            p = await create_problem(s, proposal(f"erdos_999.variants.lts_{name}"), None, status, origin="formal-conjectures")
            p.upstream = {"path": "FormalConjectures/ErdosProblems/999.lean", "name": f"Erdos999.erdos_999.variants.lts_{name}"}
            made[name] = p
        items = [
            {"id": "Erdos999.erdos_999.variants.lts_solved", "kind": "known", "solved": True, "pending": False, "claimed": False},
            {"id": "Erdos999.erdos_999.variants.lts_pending", "kind": "open", "solved": False, "pending": True, "claimed": False},
            {"id": "Erdos999.erdos_999.variants.lts_claimed", "kind": "open", "solved": False, "pending": False, "claimed": True},
            {"id": "Erdos999.erdos_999.variants.lts_done", "kind": "open", "solved": True, "pending": False, "claimed": False},
            {"id": "Erdos999.erdos_999.variants.lts_done_pending", "kind": "open", "solved": False, "pending": True, "claimed": False},
            {"id": "Unknown.not_ours", "kind": "open", "solved": True, "pending": False, "claimed": False},
        ]
        for _ in range(2):
            stats = await watch.apply_lefttosolve(s, items, "9097e2f90e66d2f6244209cb1c07f7120d17ec53")
        assert stats == {"items": 6, "leads": 4}
        await s.flush()
        leads = {lead.problem_id: lead for lead in (await s.execute(select(ProblemLead).where(ProblemLead.source == "lefttosolve"))).scalars()}
        assert leads[made["solved"].id].strong and leads[made["solved"].id].url == "https://lefttosolve.com/p/Erdos999.erdos_999.variants.lts_solved"
        assert "as a known result" in leads[made["solved"].id].detail and "9097e2f90e66" in leads[made["solved"].id].detail
        assert not leads[made["pending"].id].strong and not leads[made["claimed"].id].strong
        assert leads[made["done"].id].strong and made["done_pending"].id not in leads
        events = list((await s.execute(select(ExternalEvent).where(ExternalEvent.auto_source == "lefttosolve"))).scalars())
        assert [e.problem_id for e in events] == [made["solved"].id]
        await s.rollback()


async def test_pull_and_code_leads(transport):
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import ProblemLead
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    async with sessionmaker()() as s:
        p = await create_problem(s, proposal("erdos_999.parts.ii"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        p.upstream = {"path": "FormalConjectures/ErdosProblems/999.lean", "name": "Erdos999.erdos_999.parts.ii"}
        await s.commit()
        pull = {"number": 7885, "title": "Prove erdos_999.parts.ii", "state": "open", "merged_at": None, "html_url": "https://github.com/x/pull/7885"}
        files = [{"filename": "FormalConjectures/ErdosProblems/999.lean", "patch": "-@[category research open]\n+@[category research solved]\n theorem erdos_999.parts.ii"}]
        assert await watch.apply_pull(s, pull, files) >= 1
        assert watch.code_needle(p) == "erdos_999.parts.ii"
        hits = [
            {"repository": {"full_name": "someone/formal-conjectures"}, "path": "FormalConjectures/ErdosProblems/999.lean", "html_url": "https://github.com/a"},
            {"repository": {"full_name": "solver/breakthroughs"}, "path": "erdos999/Main.lean", "html_url": "https://github.com/solver/b"},
        ]
        assert await watch.apply_code_hits(s, p, "erdos_999.parts.ii", hits) == 1  # the fork is skipped
        await s.commit()
        sources = {(lead.source, lead.strong) for lead in (await s.execute(select(ProblemLead).where(ProblemLead.problem_id == p.id))).scalars()}
        assert sources == {("formal-conjectures-pr", False), ("github", False)}


async def test_upstream_candidates_and_feed(transport):
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import ExternalEvent, Operator
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    palomar = "https://palomar-registry.org/entry.html?id=PALOMAR-2026-03-03-000003"
    async with sessionmaker()() as s:
        p = await create_problem(s, proposal("erdos_999.variants.hard"), None, ProblemStatus.SOLVED_EXTERNALLY, origin="formal-conjectures")
        p.upstream = {"repo": watch.FC_REPO, "path": "FormalConjectures/ErdosProblems/999.lean", "name": "Erdos999.erdos_999.variants.hard", "category": "research open"}
        reporter = (await s.execute(select(Operator.id).limit(1))).scalar_one()
        s.add(ExternalEvent(kind="solved", problem_id=p.id, source_url=palomar, source_title="Palomar entry",
                            summary="A Lean proof is registered.", reported_by=reporter, confirmed=True,
                            confirm_reason="The entry proves exactly this statement."))
        await s.commit()
        slug = p.slug

    anon = Api(transport)
    candidates = {c["slug"]: c for c in await anon.get("/upstream/formal-conjectures")}
    c = candidates[slug]
    assert c["name"] == "erdos_999.variants.hard" and c["qualified"] == "Erdos999.erdos_999.variants.hard"
    assert c["edit"] == {"category": ["research open", "research solved"], "formal_proof": palomar}
    assert palomar in c["pr_body"] and "not by human experts" in c["pr_body"]
    feed = await anon.get("/feeds/problems.json")
    assert any(item["problem"] == slug and item["title"].endswith(": solved") for item in feed["items"])
    atom = await anon.client.get("/feeds/problems.atom")
    assert atom.status_code == 200 and "<feed xmlns" in atom.text and "erdos_999.variants.hard" in atom.text


async def test_settled_problem_gets_the_palomar_link_without_an_event(transport):
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import ExternalEvent, Operator
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import func, select

    async with sessionmaker()() as s:
        p = await create_problem(s, proposal("erdos_999.variants.github"), None, ProblemStatus.SOLVED_EXTERNALLY, origin="formal-conjectures")
        p.upstream = {"path": "FormalConjectures/ErdosProblems/999.lean", "name": "Erdos999.erdos_999.variants.github", "category": "research open"}
        reporter = (await s.execute(select(Operator.id).limit(1))).scalar_one()
        s.add(ExternalEvent(kind="solved", problem_id=p.id, source_url="https://github.com/solver/b", summary="Solved in a repo.",
                            reported_by=reporter, confirmed=True, confirm_reason="Checked."))
        await s.commit()
        before = (await s.execute(select(func.count()).select_from(ExternalEvent))).scalar_one()
        await watch.apply_palomar(s, [{"id": "PALOMAR-2026-04-04-000004", "title": "Proof", "formalization": {"theorem_names": ["Erdos999.erdos_999.variants.github"]}}])
        await s.commit()
        assert (await s.execute(select(func.count()).select_from(ExternalEvent))).scalar_one() == before
        slug = p.slug
    candidates = {c["slug"]: c for c in await Api(transport).get("/upstream/formal-conjectures")}
    assert candidates[slug]["edit"]["formal_proof"].endswith("PALOMAR-2026-04-04-000004")


async def test_decision_rewrites_the_watch_summary(transport):
    """The site and the digest must not call an event the weekly run checked "not checked yet"."""
    from proofxiv_server.core import events
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import ExternalEvent
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    async with sessionmaker()() as s:
        yes = await create_problem(s, proposal("erdos_999.variants.yes"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        no = await create_problem(s, proposal("erdos_999.variants.no"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        for p in (yes, no):
            await watch.record_lead(s, p, "palomar", f"https://palomar.example/{p.slug}", "A proof", "Registered.", strong=True)
        await s.commit()
        found = {e.problem_id: e for e in (await s.execute(select(ExternalEvent).where(ExternalEvent.problem_id.in_([yes.id, no.id])))).scalars()}
        assert all(e.summary == events.WATCH_PREFIX[None] + "Registered." for e in found.values())
        await events.apply_event(s, found[yes.id], True, "Checked.")
        await events.apply_event(s, found[no.id], False, "A variant only.")
        assert found[yes.id].summary == events.WATCH_PREFIX[True] + "Registered."
        assert found[no.id].summary == events.WATCH_PREFIX[False] + "Registered."
        await events.revert_event(s, found[yes.id])  # its signing key was revoked: waits for a new check
        assert found[yes.id].summary == events.WATCH_PREFIX[None] + "Registered."
        await s.rollback()


async def test_a_confirmed_disproof_marks_the_problem(transport):
    """A solved event whose check found a disproof settles the problem with the answer no."""
    from proofxiv_server.core import events
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.models import ExternalEvent
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    async with sessionmaker()() as s:
        p = await create_problem(s, proposal("erdos_999.variants.false"), None, ProblemStatus.OPEN, origin="formal-conjectures")
        await watch.record_lead(s, p, "palomar", "https://palomar.example/neg", "A disproof", "Registered.", strong=True)
        await s.commit()
        event = (await s.execute(select(ExternalEvent).where(ExternalEvent.problem_id == p.id))).scalar_one()
        await events.apply_event(s, event, True, "The entry proves the negation.", disproof=True)
        await s.commit()
        slug = p.slug
    listed = {x["slug"]: x for x in await Api(transport).get("/problems", params={"status": "solved_externally", "limit": 200})}
    assert listed[slug]["disproved"] is True
    assert (await Api(transport).get(f"/problems/{slug}"))["disproved"] is True
    async with sessionmaker()() as s:
        found = [x for x in (await decisive.digest_materials(s))["events"] if x["problem"] and x["problem"]["slug"] == slug]
        assert found and found[0]["problem"]["disproved"] is True and found[0]["check"].startswith("The entry proves")
        event = await s.get(ExternalEvent, event.id)
        await events.revert_event(s, event)
        p = await s.get(type(p), p.id)
        assert p.status is ProblemStatus.OPEN and p.disproved is False
        await s.rollback()


async def test_finishing_a_run_cancels_its_digest(transport):
    """A digest is leased only within its run: left over, it would wait in the queue forever."""
    from types import SimpleNamespace

    from proofxiv_protocol.enums import DecisiveTaskKind, DecisiveTaskStatus
    from proofxiv_server.db.models import DecisiveTask, Operator, WeeklyRun
    from proofxiv_server.db.session import sessionmaker
    from sqlalchemy import select

    async with sessionmaker()() as s:
        operator = (await s.execute(select(Operator.id).limit(1))).scalar_one()
        run = WeeklyRun(operator_id=operator, budget={})
        s.add(run)
        await s.flush()
        digest = DecisiveTask(kind=DecisiveTaskKind.DIGEST, status=DecisiveTaskStatus.READY, weekly_run_id=run.id, base_priority=10.0)
        s.add(digest)
        await s.flush()
        await decisive.finish_weekly_run(s, SimpleNamespace(id=operator), run.id, {})
        await s.refresh(digest)
        assert digest.status is DecisiveTaskStatus.CANCELLED
        await s.rollback()


async def test_a_sync_report_about_several_long_slugs(transport):
    """Each problem of a report gets its own audit row (joined slugs overflowed the subject id)."""
    from proofxiv_server.core.problems import create_problem
    from proofxiv_server.db.session import sessionmaker

    async with sessionmaker()() as s:
        slugs = []
        for name in ("erdos_999.variants." + "a" * 60, "erdos_999.variants." + "b" * 60):
            p = await create_problem(s, proposal(name), None, ProblemStatus.OPEN, origin="formal-conjectures")
            slugs.append(p.slug)
        await s.commit()
    assert len(",".join(slugs)) > 80
    bot = await agent(transport, await login(transport, "syncer"), "sync-bot")
    created = await bot.post(
        "/sync/reports",
        json={
            "problem_slugs": slugs,
            "events": [
                {"kind": "status_changed", "problem_slug": slug, "source_url": "https://example.org/x",
                 "summary": "A partial result on this problem."}
                for slug in slugs
            ],
        },
    )
    assert len(created) == 2
