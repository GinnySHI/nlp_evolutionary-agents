# Equipment lending · offline demonstration

A local application for the student society's equipment loans. Python 3 standard library only; SQLite stores records on disk. No package installation, internet connection, or external service is required to use the application.

## Start

From this folder:

```bash
python3 app.py --host 127.0.0.1 --port 8770 --db lending.db
```

Open <http://127.0.0.1:8770/>. Keep the terminal running; press Ctrl+C to stop. Start again with the same database path to retain items and loans. `lending.db` is created on first launch and should be kept with your records.

The page's **Member** and **Manager** buttons switch the demonstration view. They are not account authentication: use this as a local classroom demo, not a public multi-user deployment. Names identify members; leading/trailing spaces and letter case do not create separate borrowing allowances.

## Demonstrate the four rules

1. **Available equipment and seven-day loans:** choose an available item as a member. Borrowing records the member and a due date seven calendar days after the borrowing date.
2. **At most two active items:** borrow two items under the same member name; a third request is refused until one is returned.
3. **Outstanding loans, overdue loans, and returns:** the Manager view lists outstanding loans and due dates. An item is overdue when its due date is earlier than today's local calendar date. Record a return to clear the loan and make the item available again.
4. **Maintenance:** mark an available item under maintenance; borrowing it is refused. Clear maintenance to make it available again. An item currently on loan must be returned before it can be put under maintenance.

## Initial mock inventory

The initial database contains ten clearly labelled sample items, each available at first setup. Reopening an existing database preserves its current status.

| ID | Name | Category |
|---|---|---|
| CAM-01 | Canon EOS Camera | Camera |
| CAM-02 | Sony Handycam | Camera |
| MIC-01 | Wireless Microphone | Microphone |
| MIC-02 | Vocal Microphone | Microphone |
| PRJ-01 | Classroom Projector | Projector |
| PRJ-02 | Portable Projector | Projector |
| TRP-01 | Camera Tripod | Accessory |
| LGT-01 | LED Light | Lighting |
| REC-01 | Audio Recorder | Audio |
| SPK-01 | Portable Speaker | Audio |

## Verification

Independent QA completed: **14 tests passed in 1.356 seconds** on 2026-11-25. Run the standard-library suite from this folder:

```bash
python3 -m unittest -v test_app
```

The actual verification run used the project's Python environment: `../../.venv/bin/python -m unittest -v test_app`. No third-party test package is required. Test fixtures use isolated databases so the checks do not change your saved loans.

| Requirement | Checked evidence |
|---|---|
| Available items; seven-day borrowing | Ten unique initially available items. Borrowing on 2026-12-28 produces a due date of 2027-01-04, exactly seven days later. |
| At most two active loans | A third loan is rejected; recording a return allows another loan. Name case variations share the same allowance. |
| Outstanding and overdue loans; returns | Loans are not overdue on the due date and are overdue the following day. Returns clear active loans and restore availability. |
| Maintenance blocks borrowing | Borrowing a maintenance item is rejected. Clearing maintenance restores availability; currently borrowed items cannot enter maintenance. |

Additional checks cover persistence after reopening the SQLite database, duplicate loans, competing concurrent borrowers, real HTTP endpoints, and JSON error responses. `result.html` provides a static presentation of these outcomes and the initial inventory.

## Provenance

**Assistant-assisted delivery.** This application was implemented and checked through the assistant's developer, independent QA, and release collaboration. The original DeepSeek equipment-lending run (`class-20261125-211500-58a806`) stopped after three invalid JSON responses and produced no usable application. This delivery is separate; it is not evidence that the original model run succeeded, and its failed state has not been overwritten.
