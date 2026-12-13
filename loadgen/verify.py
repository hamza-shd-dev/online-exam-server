"""
loadgen/verify.py - correctness check: were any ACKNOWLEDGED answers lost?

The load generator writes acked.json: for every student and question, the seq and answer
text of the newest SAVE that got an ACK. This script reads the server's SQLite file and checks:

  lost_answers        ACKed answer missing in the DB, or the DB holds an OLDER seq  -> must be 0
  wrong_content       same seq in the DB but different text (corruption)             -> must be 0
  newer_in_db         DB holds a newer seq than the last ACK seen (fine: a save whose ACK
                      was lost in a crash/disconnect but was committed)
  duplicate_rows      more than one row per (student, question)                      -> must be 0
                      (impossible by the PRIMARY KEY, checked anyway)
  lost_submissions    a SUBMIT_ACK was received but no submission row exists          -> must be 0

Usage:  python loadgen/verify.py --out results/run1 --db data/exam.db
"""

import argparse
import json
import os
import sqlite3


def verify(out_dir, db_path):
    with open(os.path.join(out_dir, "acked.json"), encoding="utf-8") as f:
        acked = json.load(f)                       # {student: {"answers": {q: [seq, ans]}, "submitted": bool}}
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        stored = {(s, q): (seq, a) for s, q, a, seq in
                  db.execute("SELECT student_id, question_id, answer, seq FROM answers")}
        dup_rows = db.execute("SELECT COUNT(*) FROM (SELECT student_id, question_id, COUNT(*) c "
                              "FROM answers GROUP BY 1, 2 HAVING c > 1)").fetchone()[0]
        submitted = {r[0] for r in db.execute("SELECT student_id FROM submissions")}
    finally:
        db.close()

    result = {"acked_answers_checked": 0, "lost_answers": 0, "wrong_content": 0, "newer_in_db": 0,
              "duplicate_rows": dup_rows, "lost_submissions": 0}
    for student, info in acked.items():
        for q, (seq, answer) in info["answers"].items():
            result["acked_answers_checked"] += 1
            row = stored.get((student, q))
            if row is None or row[0] < seq:
                result["lost_answers"] += 1
            elif row[0] == seq and row[1] != answer:
                result["wrong_content"] += 1
            elif row[0] > seq:
                result["newer_in_db"] += 1
        if info.get("submitted") and student not in submitted:
            result["lost_submissions"] += 1
    with open(os.path.join(out_dir, "verify.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True)
    parser.add_argument("--db", required=True)
    args = parser.parse_args()
    print(json.dumps(verify(args.out, args.db), indent=2))
