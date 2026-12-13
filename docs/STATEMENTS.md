# D6 – Contribution statement and ethics undertaking

## Contribution statement

| Member (name, reg. no.) | Work done | Signature |
|---|---|---|
| Ali Abbas (SP25-BSE-014) | Application protocol and length-prefixed framing (`protocol.py`), thread-per-connection server V1 (`server_threaded.py`, `server_common.py`), interactive client (`client.py`), protocol tests; experiments E2 (login burst, backlog/somaxconn), E4 (TIME_WAIT, port exhaustion) and E8 (Nagle / TCP_NODELAY); report §2. | ________ |
| Hamza Shahzad (SP25-BSE-047) | Event-driven asyncio server V3 (`server_async.py`), shared request logic (`service.py`), sessions and resume (`session.py`), durable store with group commit and crash recovery (`store.py`), store and crash-recovery tests; experiments E1 (concurrency), E3 (deadline spike) and E5 (failures and recovery); report §3–4. | ________ |
| Muhammad Qais Shah (SP25-BSE-095) | NAT-aware limits (`limits.py`), metrics (`metrics.py`), load generator (`loadgen/`), isolated Docker lab with tc netem (`labnet/`), plotting; experiments E6 (heterogeneous clients, dead-peer detection) and E7 (slow clients, NAT, SYN flood); analytical capacity model; report §7–8. | ________ |
| All members | Stakeholder analysis, trade-offs and recommendation (report §1, §9–10), review of the whole report, demo preparation. | |

Commit history: commit regularly with your own name (`git config user.name "..."`), so the history shows who did what.

## Declaration of tools and AI use
Tools: Python 3.12, SQLite, Docker, tc netem, tcpdump, ss/nstat. An AI assistant (Claude) helped with parts of the code
and text; we reviewed, tested and can explain all of it. All results are from our own runs.

## Ethics undertaking (security experiments)
Each of us undertakes that:
1. The SYN-flood and slow-client techniques used in experiment E7 were run **only** against our own server, on
   loopback (127.0.0.0/8) or inside the isolated Docker network `examnet` (10.77.0.0/24, `internal: true`, verified
   to have no route to the internet).
2. We will **never** use these techniques against any production system, the university network, or any system we do
   not own or have explicit written permission to test.
3. We understand that running attack-style tests outside the isolated lab is a disciplinary matter.

| Name | Reg. no. | Signature | Date |
|---|---|---|---|
| Ali Abbas | SP25-BSE-014 | | |
| Hamza Shahzad | SP25-BSE-047 | | |
| Muhammad Qais Shah | SP25-BSE-095 | | |
