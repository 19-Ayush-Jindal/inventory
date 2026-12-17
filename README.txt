GODOWN STOCK & DUES - runs on your Mac, data stays on your Mac
=================================================================

START
  Double-click "Start Godown". A Terminal window opens and the app
  opens in your browser at http://127.0.0.1:8765
  Keep the Terminal window open while you work. Close it to stop.

  First time only: if macOS blocks the file, open System Settings >
  Privacy & Security and click "Open Anyway", or start it from
  Terminal with:  python3 server.py

UPDATING THE APP
  1. Close the Terminal window (this stops the app).
  2. Replace server.py and/or index.html with the new files.
     Never replace or delete godown.db - that is your data.
  3. Double-click "Start Godown" again.
  If a new version needs a different database layout, it upgrades
  godown.db by itself on start, after saving a full copy in backups/
  named godown-before-upgrade-....db. If anything goes wrong during an
  upgrade, nothing is changed and the Terminal window says why.

WHERE YOUR DATA IS
  godown.db       all your data, in these tables:
                    products    name, unit, purchase/sale rate,
                                opening stock, low-stock alert
                    parties     suppliers and customers, phone, place,
                                old balance
                    bills       purchase and sale bills: date, bill no,
                                party, total, paid with the bill, mode
                    bill_items  each line of a bill: product, qty, rate,
                                amount
                    payments    money received or paid later
                  and two ready-made views:
                    stock_summary   current stock of every product
                    party_dues      what each party owes / is owed
  godown.db-wal,  working files SQLite uses while the app runs.
  godown.db-shm   Do not delete them.
  backups/        a copy of godown.db for each day you start the app
                  (last 14 days + one per month for a year), plus a copy
                  before every database upgrade (these are never removed)

  The database refuses bad data by itself: a bill must point to a real
  supplier/customer and real products, quantities must be above zero,
  dates must be real dates, and a product or party that is used in
  bills cannot be deleted.

  The "Download backup" button saves everything as one .json file.
  Nothing is sent to the internet. Only this Mac can open the app.

LOOKING INSIDE THE DATABASE
  Install the free "DB Browser for SQLite" and open godown.db (close
  the app first if you want to edit). Example queries:
    SELECT * FROM party_dues WHERE due > 0 ORDER BY due DESC;
    SELECT * FROM stock_summary WHERE in_stock <= low_stock_alert;
    SELECT b.bill_date, b.bill_no, p.name, i.qty, i.rate, i.amount
      FROM bill_items i JOIN bills b ON b.id = i.bill_id
      JOIN products p ON p.id = i.product_id
      WHERE p.name LIKE '%haldi%' ORDER BY b.bill_date;

MOVING TO ANOTHER COMPUTER
  Close the app, then copy this whole folder.

RESTORING A BACKUP
  Close the app, rename godown.db to godown-old.db (and delete
  godown.db-wal / godown.db-shm if present), copy the backup file you
  want from backups/ into this folder, rename it godown.db, and start
  the app again.

Keep this folder somewhere that is backed up (iCloud Drive, Time
Machine or a pen drive) so you don't lose your records.
