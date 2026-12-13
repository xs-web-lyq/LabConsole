"""Report window/evidence rules and bounded work on synthetic ledger snapshots."""
from datetime import datetime

import pytest

from local_usage.store import TZ
from portable_console import solver_ledger
from portable_console.solver_ledger import SolverLedger, period_bounds


LABEL, BEGIN, END = period_bounds("week", week_ending="2026-12-11")


def registration(identifier, person=None, archived=False):
    person = person or identifier
    return dict(registration_id=identifier, person_id=str(person), student_id=person,
                student="Synthetic " + str(person), archived_at=BEGIN if archived else None)


def interval(identifier, registration_id, batch_id, left, right, evidence="observed"):
    return dict(interval_id=identifier, registration_id=registration_id, batch_id=batch_id,
                started=BEGIN + left, confirmed_until=BEGIN + right, evidence=evidence)


def batch(identifier, registration_id, left=0, right=100):
    return dict(batch_id=identifier, registration_id=registration_id,
                started=BEGIN + left, last_seen=BEGIN + right)


def report_ledger(registrations, batches, intervals, gaps=(), now=END + 100):
    # This target is the pure report projection; avoid creating processes or
    # mutating SQLite to manufacture a large history.
    ledger = object.__new__(SolverLedger)
    ledger.clock = lambda: now
    ledger.effective_from = BEGIN
    ledger.snapshot = lambda: dict(registrations=registrations, batches=batches,
                                   intervals=intervals, gaps=gaps, ledger_revision=7)
    return ledger


def test_week_clips_edges_and_unions_automatic_and_manual_across_registrations():
    intervals = [interval("before", "a1", "ba1", -3600, 3600),
                 interval("overlap", "a2", "ba2", 1800, 5400),
                 interval("manual", "a1", "ba1", 3600, 7200, "human-confirmed"),
                 interval("other", "b", "bb", 3600, 7200),
                 interval("other-manual", "b", "bb", 5400, 9000, "human-confirmed"),
                 interval("after", "a2", "ba2", END-BEGIN-1800, END-BEGIN+3600)]
    ledger = report_ledger([registration("a1", "A", True), registration("a2", "A"), registration("b", "B")],
                           [batch("ba1", "a1"), batch("ba2", "a2"), batch("bb", "b")], intervals)
    report = ledger.report("week", week_ending=LABEL, detail_limit=2)
    assert report["begin"] == BEGIN and report["end"] == END
    assert datetime.fromtimestamp(report["begin"], TZ).weekday() == 5
    assert report["coverage"] == "observed"
    assert report["details_total"] == 6 and report["details_truncated"]
    assert len(report["details"]) == 2 and report["details"][0]["started"] == BEGIN
    rows = {row["student_id"]: row for row in report["summary"]}
    assert (rows["A"]["automatic_hours"], rows["A"]["manual_hours"], rows["A"]["total_hours"]) == (2, .5, 2.5)
    assert (rows["B"]["automatic_hours"], rows["B"]["manual_hours"], rows["B"]["total_hours"]) == (1, .5, 1.5)
    assert not rows["A"]["pending_review"] and not rows["B"]["pending_review"]


@pytest.mark.parametrize("spans,gap", [
    ([(0, 10, "observed"), (10, 30, "human-confirmed")], dict(started=-10, ended=30)),
    ([(0, 10, "observed"), (11, 30, "human-confirmed")], dict(started=0, ended=30)),
    ([(0, 10, "observed"), (10.0000005, 30, "human-confirmed")], dict(started=0, ended=30)),
    ([(0, 10, "observed"), (10.000005, 30, "human-confirmed")], dict(started=0, ended=30)),
    ([], dict(started=0, ended=0, review_required=1)),
    ([], dict(started=0, ended=0, review_required=1, resolved_by="reviewed")),
    ([], dict(started=-10, ended=0, review_required=1)),
    ([], dict(started=END-BEGIN, ended=END-BEGIN+10, review_required=1)),
    ([(0, END-BEGIN, "human-confirmed")], dict(started=-10, ended=None)),
    ([], dict(started=0, ended=.0000005)),
])
def test_pending_coverage_preserves_existing_gap_rules(spans, gap):
    intervals = [interval(str(i), "a", "ba", left, right, evidence)
                 for i, (left, right, evidence) in enumerate(spans)]
    gap = {**gap, "batch_id": "ba", "started": BEGIN + gap["started"],
           "ended": BEGIN + gap["ended"] if gap["ended"] is not None else None}
    # Independent batch evidence cannot fill this batch's missing evidence.
    intervals.append(interval("sibling", "b", "bb", -10, END-BEGIN+100))
    ledger = report_ledger([registration("a"), registration("b")], [batch("ba", "a"), batch("bb", "b")], intervals, [gap])
    expected = SolverLedger._gap_pending(gap, intervals, END+100, BEGIN, END)
    report = ledger.report("week", week_ending=LABEL)
    row = next((row for row in report["summary"] if row["student_id"] == "a"), None)
    assert bool(row and row["pending_review"]) is expected
    assert report["coverage"] == ("partial" if expected else "observed")


class CountedIntervals(list):
    def __init__(self, values):
        super().__init__(values)
        self.visits = 0

    def __iter__(self):
        for value in super().__iter__():
            self.visits += 1
            yield value


class CountedIdentity(str):
    def __new__(cls, value, counts):
        result = super().__new__(cls, value)
        result.counts = counts
        return result

    def __eq__(self, other):
        self.counts[0] += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


@pytest.mark.parametrize("count", [300, 1200])
def test_many_people_and_batches_do_not_rescan_whole_history(count):
    comparisons = [0]
    registrations = [registration(f"r{n}", CountedIdentity(f"P{n:05}", comparisons)) for n in range(count)]
    batches = [batch(f"b{n}", f"r{n}") for n in range(count)]
    intervals = CountedIntervals([interval(f"i{n}-{part}", f"r{n}", f"b{n}", left, right, evidence)
        for n in range(count) for part, (left, right, evidence) in enumerate(
            ((0, 10, "observed"), (5, 20, "observed"), (15, 30, "human-confirmed")))])
    gaps = [dict(batch_id=f"b{n}", started=BEGIN, ended=BEGIN+30) for n in range(count)]
    report = report_ledger(registrations, batches, intervals, gaps).report("week", week_ending=LABEL, detail_limit=5)
    assert len(report["summary"]) == count and report["details_total"] == count*3
    assert len(report["details"]) == 5 and report["details_truncated"]
    assert intervals.visits <= len(intervals)*3
    assert comparisons[0] < count*32
    assert report["coverage"] == "observed"
    assert all(row["automatic_hours"] == 20/3600 and row["manual_hours"] == 10/3600
               and not row["pending_review"] for row in report["summary"])


def test_many_fully_covered_gaps_in_one_batch_do_not_repeat_union_work(monkeypatch):
    count = 2000
    intervals = CountedIntervals([interval(str(n), "a", "ba", n*2, n*2+1) for n in range(count)])
    gaps = [dict(batch_id="ba", started=BEGIN+n*2, ended=BEGIN+n*2+1) for n in range(count)]
    union_items = [0]
    original_union = solver_ledger.union_seconds
    def counted_union(spans):
        union_items[0] += len(spans)
        return original_union(spans)
    monkeypatch.setattr(solver_ledger, "union_seconds", counted_union)
    report = report_ledger([registration("a")], [batch("ba", "a")], intervals, gaps).report("week", week_ending=LABEL)
    assert intervals.visits <= count*3 and union_items[0] <= count*3
    assert report["coverage"] == "observed" and not report["summary"][0]["pending_review"]
    assert report["summary"][0]["total_hours"] == count/3600
