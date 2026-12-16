"""Deterministic generator for Family A: schema-bound tasks with deterministic checks.

Six task kinds x three declared difficulties x 8 = 144 tasks. Declared difficulty is a
PLACEHOLDER: replace it with measured difficulty (small-model pass rate) via
`python -m evals.runner measure-difficulty` once you have real rollouts.
These synthetic tasks make week-1 baselines possible; swap in or add realistic
agent workloads (families B/C) before you draw conclusions you'd publish.
"""
from __future__ import annotations

import json
import random
from pathlib import Path

SEED = 1337
PER_DIFFICULTY = 8
OUT = Path(__file__).with_name("family_a.jsonl")
SYSTEM = "You are a precise assistant. Follow the requested output format exactly and output nothing else."

THINGS = ["blender", "backpack", "headphones", "desk lamp", "water bottle", "keyboard", "jacket", "router"]
CLIENTS = ["Acme Ltd", "Northwind Traders", "Globex Corp", "Initech", "Umbrella Logistics"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]

# One distinct sentence per task: reusing a template would make "independent" tasks near-copies
# and the bootstrap CIs too narrow.
SENTIMENT_TEMPLATES = {
    "easy": [
        ("positive", "I absolutely loved the {t}; would happily buy it again."),
        ("positive", "The {t} works perfectly and I'm delighted with it."),
        ("negative", "Terrible {t}. It broke after one day and support ignored me."),
        ("negative", "This {t} is awful and a complete waste of money."),
        ("positive", "Best {t} I have ever owned, fantastic quality."),
        ("positive", "Five stars. My whole family is thrilled with the {t}."),
        ("negative", "Very disappointed: the {t} arrived damaged and the refund was refused."),
        ("negative", "I hate this {t}. Avoid it at all costs."),
    ],
    "medium": [
        ("neutral", "The {t} arrived on Tuesday in a brown cardboard box."),
        ("neutral", "I ordered the {t} in the grey colour, standard size."),
        ("positive", "Setup took a while, but the {t} has been a joy to use ever since."),
        ("negative", "The {t} looks nice in photos; in person the finish is already peeling."),
        ("negative", "Second {t} from this brand, and the second one to fail within a month."),
        ("positive", "My old {t} lasted ten years, and this one already feels better built."),
        ("neutral", "The box contains the {t}, a manual, and a warranty card."),
        ("neutral", "This {t} replaces the model I bought in 2019."),
    ],
    "hard": [
        ("positive", "Not bad at all, the {t} honestly exceeded what I expected."),
        ("negative", "I really wanted to love the {t}, but it just feels cheap and flimsy."),
        ("neutral", "The {t} does what the listing says. Nothing more, nothing less."),
        ("positive", "I expected to hate the {t}, but I can't stop recommending it."),
        ("negative", "The {t} isn't terrible, but I regret buying it."),
        ("neutral", "Delivery of the {t} took five days; it is the grey model as pictured."),
        ("negative", "Great {t}, if you enjoy contacting customer support every week."),
        ("positive", "My only complaint about the {t} is that I didn't buy it sooner."),
    ],
}


def _task(task_id, family, difficulty, prompt, check, reference):
    return {"id": task_id, "family": family, "difficulty": difficulty,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            "check": check, "reference": reference}


def sentiment_tasks(rng: random.Random):
    for diff in ("easy", "medium", "hard"):
        pool = SENTIMENT_TEMPLATES[diff]
        for i in range(PER_DIFFICULTY):
            label, tpl = pool[i]
            text = tpl.format(t=rng.choice(THINGS))
            prompt = ("Classify the sentiment of this product review as exactly one word: "
                      f"positive, negative, or neutral.\n\nReview: {text}")
            check = {"type": "exact_match", "expected": label, "labels": ["positive", "negative", "neutral"]}
            yield _task(f"A-sent-{diff[0]}{i:02d}", "sentiment", diff, prompt, check, label)


def _money(cents: int) -> str:
    return f"{cents / 100:,.2f}"


def invoice_tasks(rng: random.Random):
    for diff in ("easy", "medium", "hard"):
        for i in range(PER_DIFFICULTY):
            inv = f"INV-{rng.randint(10000, 99999)}"
            y, m, d = rng.choice([2024, 2025, 2026]), rng.randint(1, 12), rng.randint(1, 28)
            iso = f"{y}-{m:02d}-{d:02d}"
            cur = rng.choice(["USD", "EUR", "GBP"])
            client = rng.choice(CLIENTS)
            if diff == "easy":
                total = rng.randint(10_000, 900_000)
                text = f"Invoice {inv} was issued on {iso} to {client} for a total of {cur} {_money(total)}."
            elif diff == "medium":
                total = rng.randint(10_000, 900_000)
                text = (f"{client} received invoice {inv} dated {d} {MONTHS[m - 1]} {y}. "
                        f"The amount due is {_money(total)} {cur}.")
            else:
                sub = rng.randint(50_000, 900_000)
                tax = rng.randint(1_000, 90_000)
                total = sub + tax
                late = rng.randint(500, 5_000)
                text = (f"Invoice {inv} ({d} {MONTHS[m - 1]} {y}) to {client}: subtotal {cur} {_money(sub)}, "
                        f"tax {cur} {_money(tax)}, total payable {cur} {_money(total)}. Payment is due in 30 "
                        f"days; a late fee of {cur} {_money(late)} applies after that.")
            expected = {"invoice_id": inv, "date": iso, "currency": cur, "total": total / 100}
            prompt = ("Extract the invoice details from the text below. Respond with only a JSON object with "
                      "keys invoice_id (string), date (ISO YYYY-MM-DD string), currency (ISO 4217 code), "
                      f"total (number, the total payable).\n\nText: {text}")
            check = {"type": "json_fields", "expected": expected, "numeric_fields": ["total"],
                     "tolerance": 0.005}
            yield _task(f"A-inv-{diff[0]}{i:02d}", "invoice", diff, prompt, check, json.dumps(expected))


def _fmt(x: float) -> str:
    return f"{x:g}"


def arithmetic_tasks(rng: random.Random):
    for diff in ("easy", "medium", "hard"):
        for i in range(PER_DIFFICULTY):
            if diff == "easy":
                p, n_ = rng.randint(2, 9), rng.randint(3, 12)
                cost = p * n_
                pay = (cost // 10 + 1) * 10
                ans = pay - cost
                text = (f"Maya buys {n_} notebooks at ${p} each and pays with a ${pay} bill. "
                        "How much change does she get, in dollars?")
            elif diff == "medium":
                price, off, k = rng.choice([40, 60, 80, 120, 150, 200]), rng.choice([10, 20, 25, 30]), rng.randint(2, 5)
                ans = k * price * (100 - off) / 100
                text = (f"A jacket normally costs ${price}. During a sale it is {off}% off. Tom buys {k} "
                        "jackets at the sale price. How much does he pay in total, in dollars?")
            else:
                s1, s2 = rng.choice([40, 48, 60, 72, 80]), rng.choice([40, 48, 60, 72, 80])
                t1, t2 = rng.choice([15, 30, 45, 75, 90]), rng.choice([15, 30, 45, 75, 90])
                ans = (s1 * t1 + s2 * t2) // 60 * 1000
                text = (f"A cyclist rides at {s1} km/h for {t1} minutes, then at {s2} km/h for {t2} minutes. "
                        "What total distance did the cyclist cover, in metres?")
            prompt = f"Solve the problem. Answer with only the final number.\n\n{text}"
            check = {"type": "numeric", "expected": float(ans), "tolerance": 0.01}
            yield _task(f"A-arith-{diff[0]}{i:02d}", "arithmetic", diff, prompt, check, _fmt(ans))


def _clock(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _covered(intervals: list[tuple[int, int]]) -> int:
    """Minutes covered by at least one interval."""
    return len({m for start, end in intervals for m in range(start, end)})


def sla_tasks(rng: random.Random):
    """Downtime -> uptime band -> credit. Medium adds excluded maintenance, hard adds overlaps."""
    for diff in ("easy", "medium", "hard"):
        for i in range(PER_DIFFICULTY):
            fee = rng.randint(8, 90) * 100
            n_out, n_maint = {"easy": (2, 0), "medium": (4, 2), "hard": (7, 3)}[diff]
            rows, outages = [], {}
            for j in range(n_out + n_maint):
                # Hard reuses days so outages can overlap; otherwise every row gets its own day.
                day = rng.randint(1, 3) if diff == "hard" and j < n_out else 10 + j
                start = rng.randint(540, 700) if diff == "hard" else rng.randint(0, 1200)
                end = start + rng.randint(11, 170)
                kind = "outage" if j < n_out else "scheduled maintenance"
                if kind == "outage":
                    outages.setdefault(day, []).append((start, end))
                rows.append((day, start, f"day {day}, {_clock(start)}-{_clock(end)}, {kind}"))
            down = sum(_covered(v) for v in outages.values())
            pct = 0 if down <= 43 else 10 if down <= 432 else 25 if down <= 2160 else 50
            credit = fee * pct / 100
            prompt = ("Work out the SLA credit for a 30-day month (43,200 minutes).\n"
                      "Rules: only outages count as downtime; scheduled maintenance does not. Minutes covered by "
                      "more than one outage count once. Credit as a share of the monthly fee: downtime up to 43 "
                      "minutes 0%, 44 to 432 minutes 10%, 433 to 2160 minutes 25%, more than 2160 minutes 50%.\n"
                      "Respond with only a JSON object with keys downtime_minutes (number) and credit_usd "
                      f"(number).\n\nMonthly fee: ${fee}\nEvents:\n" + "\n".join(r[2] for r in sorted(rows)))
            expected = {"downtime_minutes": down, "credit_usd": credit}
            check = {"type": "json_fields", "expected": expected, "numeric_fields": list(expected)}
            yield _task(f"A-sla-{diff[0]}{i:02d}", "sla_credit", diff, prompt, check, json.dumps(expected))


def log_tasks(rng: random.Random):
    """Which requests ultimately failed? A 5xx followed by a successful retry is not a failure."""
    services = ["auth", "billing", "search", "upload"]
    for diff in ("easy", "medium", "hard"):
        for i in range(PER_DIFFICULTY):
            n_req = {"easy": 5, "medium": 12, "hard": 24}[diff]
            while True:
                lines, failed = [], {}
                for rid in rng.sample(range(100, 1000), n_req):
                    svc, t = rng.choice(services), rng.randint(0, 900)
                    n_attempts = 1 if diff == "easy" else rng.randint(1, 3)
                    statuses = [rng.choice([500, 502, 503]) for _ in range(n_attempts - 1)]
                    statuses.append(rng.choice([200, 200, 404, 500, 503]))
                    for status in statuses:
                        lines.append((t, rid, f"svc={svc} req=r{rid} status={status}"))
                        t += rng.randint(5, 200)
                    if statuses[-1] >= 500:
                        failed[svc] = failed.get(svc, 0) + 1
                top = sorted(failed.values(), reverse=True)
                if top and (len(top) == 1 or top[0] > top[1]):  # the worst service must be unambiguous
                    break
            expected = {"failed_requests": sum(top), "worst_service": max(failed, key=failed.get)}
            log = "\n".join(f"10:{t // 60:02d}:{t % 60:02d} {text}" for t, _, text in sorted(lines))
            prompt = ("Analyse the request log. A request may be retried, and every attempt is logged with the "
                      "same req id. A request failed if its last attempt has a 5xx status; 4xx is not a failure. "
                      "Respond with only a JSON object with keys failed_requests (number of distinct failed "
                      "requests) and worst_service (the svc with the most failed requests).\n\n" + log)
            check = {"type": "json_fields", "expected": expected, "numeric_fields": ["failed_requests"]}
            yield _task(f"A-log-{diff[0]}{i:02d}", "log_triage", diff, prompt, check, json.dumps(expected))


def ledger_tasks(rng: random.Random):
    """Find amounts that differ and payments missing from the bank statement."""
    for diff in ("easy", "medium", "hard"):
        for i in range(PER_DIFFICULTY):
            n, n_diff, n_missing = {"easy": (6, 1, 1), "medium": (14, 2, 2), "hard": (30, 4, 3)}[diff]
            ledger = {f"P{x}": rng.randint(1_000, 99_999) for x in rng.sample(range(1000, 10_000), n)}
            odd = rng.sample(sorted(ledger), n_diff + n_missing)
            changed, missing = sorted(odd[:n_diff]), sorted(odd[n_diff:])
            # Mismatches are small on purpose: one to nine cents.
            bank = {k: v + (rng.randint(1, 9) if k in changed else 0) for k, v in ledger.items() if k not in missing}
            order = list(bank)
            rng.shuffle(order)
            prompt = ("Reconcile the ledger against the bank statement. Respond with only a JSON object with keys "
                      "mismatched (array of payment ids present in both with different amounts) and missing (array "
                      "of ledger ids absent from the bank statement). Sort both arrays ascending.\n\nLedger:\n"
                      + "\n".join(f"{k} {_money(v)}" for k, v in ledger.items()) + "\n\nBank statement:\n"
                      + "\n".join(f"{k} {_money(bank[k])}" for k in order))
            expected = {"mismatched": changed, "missing": missing}
            check = {"type": "json_fields", "expected": expected}
            yield _task(f"A-led-{diff[0]}{i:02d}", "ledger", diff, prompt, check, json.dumps(expected))


def main() -> None:
    rng = random.Random(SEED)
    tasks = [*sentiment_tasks(rng), *invoice_tasks(rng), *arithmetic_tasks(rng),
             *sla_tasks(rng), *log_tasks(rng), *ledger_tasks(rng)]
    # Balanced dev/holdout split inside every (family, difficulty) group.
    counters: dict[tuple, int] = {}
    for t in tasks:
        key = (t["family"], t["difficulty"])
        t["split"] = "holdout" if counters.get(key, 0) % 2 == 0 else "dev"
        counters[key] = counters.get(key, 0) + 1
    OUT.write_text("\n".join(json.dumps(t) for t in tasks) + "\n")
    n_hold = sum(t["split"] == "holdout" for t in tasks)
    print(f"wrote {len(tasks)} tasks to {OUT} ({n_hold} holdout, {len(tasks) - n_hold} dev)")


if __name__ == "__main__":
    main()
