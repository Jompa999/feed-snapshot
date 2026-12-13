# feed-snapshot

A small scheduled job that reads a fixed list of public RSS, Atom and JSON endpoints (`plan.json`) every three
hours and publishes what it saw as an open dataset on the `data` branch:

    data/<YYYY-MM-DD>/<HHMM>.jsonl.gz   one record per entry: l (endpoint label), t (title, max 220 chars),
                                        u (link), ts (publish time, UTC), m (public counters such as points or views)
    data/latest.json                    the last run: requests, successes, record count, errors

Only titles, links, times and public counters are kept: no post bodies and no author fields. The last 30 days are
kept. Requests are few (one per endpoint per run, six at a time) and identify themselves in the User-Agent.

Run it yourself: `python snapshot.py` (Python 3.10+, standard library only).

The code is MIT licensed. The records point to their original publishers, who own the content.
