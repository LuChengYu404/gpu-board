"""Rolling physical GPU samples. History is never used for eligibility."""
from contextlib import closing
import sqlite3
import time

WINDOWS = {300: 1, 1800: 1, 7200: 20, 86400: 240}
ROUTES = {'/history.json?seconds=' + str(s): s for s in WINDOWS}


class History:
    def __init__(self, path):
        self.path = path

    def record(self, report):
        stamp, node = report['sampled_at'], report['id']
        if not stamp:
            return
        rows = [(stamp, node, g['uuid'], g['index'], g['util'], g['used_mib'],
                 g['total_mib'], g['power_w'], g['temp_c']) for g in report['gpus']]
        with closing(sqlite3.connect(self.path, timeout=.3)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                stamp INTEGER, node TEXT, uuid TEXT, idx INTEGER, util INTEGER,
                used INTEGER, total INTEGER, watts REAL, temp INTEGER,
                PRIMARY KEY(stamp, node, uuid)) WITHOUT ROWID""")
            db.execute("DELETE FROM samples WHERE stamp < ?", (int(time.time())-max(WINDOWS),))
            db.executemany("INSERT OR REPLACE INTO samples VALUES(?,?,?,?,?,?,?,?,?)", rows)

    def read(self, seconds, devices):
        now = int(time.time())
        step = WINDOWS[seconds]
        result = dict(now=now, seconds=seconds, step=step, series=[])
        if not self.path.exists():
            return result
        # Split at interruptions before averaging so even long views retain gaps.
        sql = """
            WITH raw AS (
                SELECT *, stamp - lag(stamp) OVER
                    (PARTITION BY node,uuid ORDER BY stamp) AS gap
                FROM samples WHERE stamp BETWEEN ? AND ?
            ), segments AS (
                SELECT *, sum(CASE WHEN gap > 15 THEN 1 ELSE 0 END) OVER
                    (PARTITION BY node,uuid ORDER BY stamp) AS segment
                FROM raw
            )
            SELECT node,uuid,idx,min(stamp),max(stamp),round(avg(util),1),
                   round(avg(100.0*used/total),2),round(avg(used)),round(avg(watts),1),
                   round(avg(temp),1),max(util)
            FROM segments
            GROUP BY node,uuid,segment,stamp / ?
            ORDER BY node,uuid,min(stamp)
        """
        groups = {}
        with closing(sqlite3.connect(self.path, timeout=1)) as db:
            # The application container has a read-only root filesystem.
            db.execute("PRAGMA temp_store=MEMORY")
            for node, uuid, idx, *point in db.execute(sql, (now-seconds, now+5, step)):
                if node not in devices:
                    continue
                key = node, uuid
                if key not in groups:
                    groups[key] = dict(id=node, uuid=uuid, index=idx, points=[])
                groups[key]['points'].append(point)
        result['series'] = list(groups.values())
        return result
