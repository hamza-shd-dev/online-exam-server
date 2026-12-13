# Online-Exam Application Protocol (version 1)

Transport: **one persistent TCP connection per student** (default port 9000).

## 1. Framing

Every message, in both directions, is one frame:

```
 0               4                                   4+N
 +---------------+-----------------------------------+
 | length N      | body: N bytes of UTF-8 JSON       |
 | uint32, big-  | (a JSON object with a "type")     |
 | endian        |                                   |
 +---------------+-----------------------------------+
```

* Maximum body size is 4 MB (`MAX_MESSAGE_SIZE`). A larger length means `ERROR TOO_LARGE`, and the server closes the connection.
* **Partial reads:** the receiver loops until it has exactly 4 bytes, then exactly N bytes
  (`recv_exact` in `protocol.py`; `readexactly` in asyncio).
* **Partial writes:** the sender loops until `send()` has accepted every byte (`send_all`;
  `writer.drain()` in asyncio).
* Any request may carry `"close": true`: the server sends the reply and then closes the connection (used only by experiment E4 to compare which side gets TIME_WAIT).
* Every request may carry `req_id` (an integer). The server copies it into the reply, so the client can match replies to requests.

Example frame for `{"type":"HEARTBEAT","token":"ab12"}` (35-byte body):
`00 00 00 23 7b 22 74 79 70 65 22 3a ...`

## 2. Messages

### LOGIN (no token needed)
```json
→ {"type":"LOGIN","req_id":1,"student_id":"S0001","password":"pw0001"}
← {"type":"LOGIN_OK","req_id":1,"student_id":"S0001","token":"6eaaeb8e1a31cb1c9bd54562607bd6d4",
   "remaining_ms":3596504,"server_time":1796155755.35,"saved":{},"last_seq":0,"submitted":false}
```
LOGIN is idempotent: if the student already has a session (for example, their client crashed and lost the token), the **same** token is returned, together with what the server already holds.

### GET_PAPER
```json
→ {"type":"GET_PAPER","req_id":2,"token":"6eaa..."}
← {"type":"PAPER","req_id":2,"title":"CN Mid-Term (simulated)","remaining_ms":3596480,
   "paper":{"questions":[{"id":"Q1","kind":"mcq","marks":2,"text":"...","options":["A","B","C","D"]}, ...]}}
```

### SAVE (auto-save one answer)
```json
→ {"type":"SAVE","req_id":3,"token":"6eaa...","seq":1,"question_id":"Q1","answer":"B"}
← {"type":"ACK","req_id":3,"ack_seq":1,"question_id":"Q1","duplicate":false,"remaining_ms":3596473}
```
* `seq` is a positive integer. The client increases it for **every new save** in the whole exam. After LOGIN/RESUME, the client continues from `last_seq + 1`.
* **The ACK is sent only after the answer is committed to SQLite** (WAL, `synchronous=FULL`).
* Idempotency rule, per (student, question):
  * `seq` > stored seq → the answer is stored, `duplicate:false`
  * `seq` ≤ stored seq → nothing changes, `duplicate:true` (a retry after a lost ACK, or an old answer arriving late)
  * Both cases get an ACK, so the client stops retrying.

### HEARTBEAT
```json
→ {"type":"HEARTBEAT","req_id":4,"token":"6eaa..."}
← {"type":"HEARTBEAT_ACK","req_id":4,"remaining_ms":3596410,"server_time":1796155755.44}
```
The client sends one every 20 s. It keeps the server's idle timer, and any NAT mapping on the path, alive. It also refreshes the countdown from the server clock.

### SUBMIT
```json
→ {"type":"SUBMIT","req_id":5,"token":"6eaa..."}
← {"type":"SUBMIT_ACK","req_id":5,"duplicate":false,"submitted_ts":1796155755.48,"remaining_ms":3596347}
```
A second SUBMIT returns `duplicate:true` with the original time. SUBMIT is accepted until `end + submit_grace_s` (5 s), to allow for network delay on deadline presses. Any SAVE after SUBMIT gets `ALREADY_SUBMITTED`.

### RESUME (after reconnecting)
```json
→ {"type":"RESUME","req_id":1,"token":"6eaa..."}
← {"type":"RESUME_OK","req_id":1,"student_id":"S0001","remaining_ms":3596380,
   "saved":{"Q1":3,"Q2":2},"last_seq":3,"submitted":false}
```
`saved` maps each question to the highest seq the server has **durably** stored. The client resends any un-ACKed save whose seq is larger.

### ERROR
```json
← {"type":"ERROR","req_id":3,"code":"BUSY","message":"server busy, retry later","retry_after_ms":500}
```

| code | meaning | connection | client action |
|---|---|---|---|
| BAD_REQUEST | unknown type, missing/invalid field | stays open (closed if the frame itself is broken JSON) | fix the request, don't retry |
| AUTH_FAILED | wrong id/password | open | ask the user |
| INVALID_TOKEN | unknown token | open | LOGIN again |
| BUSY | connection or in-flight limit reached | closed if rejected at accept, otherwise open | wait `retry_after_ms` + jitter, retry |
| RATE_LIMITED | per-IP (before login) or per-session limit | open | wait `retry_after_ms`, retry |
| TIME_UP | deadline passed | open | stop saving |
| ALREADY_SUBMITTED | SAVE after SUBMIT | open | none |
| TOO_LARGE | frame > 4 MB | **closed** | — |
| TIMEOUT | idle / read / login timeout | **closed** | reconnect + RESUME |
| SERVER_ERROR | database commit failed; **nothing stored** | open | retry (same seq) |

## 3. Session state machine (per connection)

```
          connect
             |
             v
   +--------------------+  login_timeout (20 s) / garbage frame  +--------+
   |  UNAUTHENTICATED   |--------------------------------------->| CLOSED |
   | (counts against    |                                        +--------+
   |  per-IP limit)     |                                            ^
   +--------------------+                                            |
             | LOGIN ok / RESUME ok                                  |
             v                                                       |
   +--------------------+  idle 75 s / read timeout 15 s / FIN / RST |
   |   AUTHENTICATED    |--------------------------------------------+
   | GET_PAPER, SAVE,   |
   | HEARTBEAT, SUBMIT  |
   | (per-session rate) |
   +--------------------+
```
The **session** (token, saved answers, submission) lives in the database. It outlives any single connection and any server restart.

## 4. How the server handles bad input and disconnects

* **Invalid JSON / no `type` / bad length:** the server can no longer trust where the next frame starts. It sends an ERROR and closes the connection.
* **Valid frame with bad content:** `BAD_REQUEST`, and the connection stays open.
* **Client vanishes without FIN** (power loss, Wi-Fi gone): no data arrives. The idle timeout (75 s) or TCP keep-alive (60 s + 5×10 s) closes the half-open socket. The session is kept, so the student can RESUME from any new connection.
* **Connection breaks during a SAVE:** the client cannot tell whether the answer was stored. It reconnects, RESUMEs, and resends the same `seq`. The server either stores it (if it never arrived) or answers `duplicate:true`. Either way, exactly one copy exists.
* **Server crash:** everything ACKed is already in SQLite. On restart, `Store.load_state()` rebuilds memory from the database. The exam end time is also read from the database, so the timer does not reset.

## 5. Who closes the connection
Normally the **client** closes (after SUBMIT, or when the student leaves). The side that closes first ends up in TIME_WAIT. Letting the clients close spreads TIME_WAIT across 2,000 machines, instead of piling it up on the server's port. The server closes only on errors, timeouts and rejections.
