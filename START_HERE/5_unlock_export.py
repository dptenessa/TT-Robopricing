"""Unlock price and campaign editing after a local test partner-pack export."""
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import re
import sqlite3

ROOT=Path(__file__).resolve().parents[1]


def database_path(root):
    path=Path(root)/'outputs/promo_planner/promo_schedule.db'
    if not path.is_file():raise FileNotFoundError('Pricing database not found: '+str(path))
    return path


def _pack_key(value):
    return str(value or '').strip().replace('\\', '/').rstrip('/').casefold()


def _same_pack(left, right):
    left, right = _pack_key(left), _pack_key(right)
    if not left or not right:
        return False
    # A legacy record may contain only a filename, rather than a full path.
    return left == right or ('/' not in left or '/' not in right) and left.rsplit('/', 1)[-1] == right.rsplit('/', 1)[-1]


def _campaigns_for_pack(con, effective, pack):
    if not pack:
        return []
    columns = {row[1] for row in con.execute('PRAGMA table_info(campaigns)')}
    if not {'id', 'name', 'start_date', 'end_date', 'official_partner_pack', 'official_partner_pack_at'} <= columns:
        return []
    return [dict(row) for row in con.execute(
        "SELECT * FROM campaigns WHERE (start_date='' OR start_date<=?) AND end_date>=?",
        (effective, effective)) if _same_pack(row['official_partner_pack'], pack)]


def locked_dates(root=ROOT, *, today=None):
    today=today or date.today()
    with closing(sqlite3.connect(database_path(root).resolve().as_uri()+'?mode=ro',uri=True)) as con:
        con.row_factory=sqlite3.Row
        result=[]
        for row in con.execute("SELECT id,effective_from,label,metadata_json FROM pricing_change_sets WHERE source='price_date' AND undone_at='' ORDER BY effective_from DESC,id DESC"):
            meta=json.loads(row['metadata_json'] or '{}')
            campaigns = _campaigns_for_pack(con, row['effective_from'], meta.get('partner_pack', ''))
            if row['effective_from']>=today.isoformat() and (meta.get('official') or campaigns):
                result.append(dict(id=row['id'],date=row['effective_from'],label=row['label'],pack=meta.get('partner_pack',''),key_date=meta.get('key_date',''),campaign_count=len(campaigns)))
        return result


def unlock_price_date(root, event_id, *, today=None):
    """Clear the selected date lock and its matching test-pack campaign marks.

    Keep all prices, campaign rules, execution records, files and export history.
    Campaigns attached to a different pack are never unlocked. Real START/END
    execution records and imported-live status are independent locks, not export
    flags; leave those campaigns alone and explain them in the result.
    """
    today=today or date.today()
    with closing(sqlite3.connect(database_path(root),timeout=10)) as con:
        con.row_factory=sqlite3.Row
        try:
            con.execute('BEGIN IMMEDIATE')
            selected=con.execute("SELECT * FROM pricing_change_sets WHERE id=? AND source='price_date' AND undone_at=''",(int(event_id),)).fetchone()
            if selected is None:raise ValueError('This price date no longer exists.')
            if selected['effective_from']<today.isoformat():raise ValueError('This date is in the past. Choose today or a future date to continue editing.')
            selected_meta=json.loads(selected['metadata_json'] or '{}')
            key=selected_meta.get('key_date')
            if not key:raise ValueError('The selected price date has no timeline key.')
            count=0
            for row in con.execute("SELECT id,metadata_json FROM pricing_change_sets WHERE source='price_date' AND undone_at='' AND effective_from=?",(selected['effective_from'],)).fetchall():
                meta=json.loads(row['metadata_json'] or '{}')
                if meta.get('key_date')==key and meta.get('official'):
                    meta['official']=False
                    con.execute('UPDATE pricing_change_sets SET metadata_json=? WHERE id=?',(json.dumps(meta),row['id']))
                    count+=1
            unlocked, skipped = [], []
            for campaign in _campaigns_for_pack(con, selected['effective_from'], selected_meta.get('partner_pack', '')):
                executed = False
                if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='executions'").fetchone():
                    executed = con.execute("SELECT 1 FROM executions WHERE campaign_id=? AND action IN ('START','END') LIMIT 1", (campaign['id'],)).fetchone() is not None
                if executed or campaign.get('status') == 'ACTIVE_IMPORTED':
                    skipped.append(campaign['name'] + ' (already executed or imported live)')
                    continue
                con.execute("UPDATE campaigns SET official_partner_pack='',official_partner_pack_at='' WHERE id=?", (campaign['id'],))
                unlocked.append(campaign['name'])
            con.commit()
            return dict(date=selected['effective_from'],count=count,campaign_count=len(unlocked),campaigns=unlocked,skipped=skipped)
        except Exception:
            con.rollback()
            raise


def main():
    import tkinter as tk
    from tkinter import messagebox
    window=tk.Tk();window.title('Unlock test export and promotions');window.geometry('900x320')
    tk.Label(window,text='Close Pricing Editor first. Select the date locked by your local test export.',padx=14,pady=14).pack(anchor='w')
    try:items=locked_dates()
    except Exception as exc:messagebox.showerror('Cannot read pricing dates',str(exc),parent=window);window.destroy();return
    if not items:messagebox.showinfo('No locked dates','No test-export price or campaign locks for today or the future were found.',parent=window);window.destroy();return
    box=tk.Listbox(window,width=110,height=7,font=('Segoe UI',10));box.pack(fill='both',expand=True,padx=14)
    for item in items:
        filename=re.split(r'[/\\]',item['pack'])[-1]
        box.insert('end',f"{item['date']} | {item['label']} | {item['campaign_count']} promos | {filename}")
    box.selection_set(0)
    def unlock():
        selection=box.curselection()
        if not selection:return
        try:
            result=unlock_price_date(ROOT,items[selection[0]]['id'])
            text = (f"Unlocked {result['count']} price-date marker(s) and {result['campaign_count']} promotion(s) for {result['date']}.\n\n"
                    'Reopen Pricing Editor and select that timeline date.\nPrices, promo conditions and history are unchanged.')
            if result['campaigns']:
                text += '\n\nPromotions unlocked:\n' + '\n'.join(result['campaigns'])
            if result['skipped']:
                text += '\n\nStill locked independently of the test export:\n' + '\n'.join(result['skipped'])
            messagebox.showinfo('Unlock result',text,parent=window)
            window.destroy()
        except Exception as exc:messagebox.showerror('Could not unlock',str(exc),parent=window)
    tk.Button(window,text='Unlock date and its promotions',command=unlock,padx=16,pady=8).pack(pady=14)
    window.mainloop()


if __name__=='__main__':main()
