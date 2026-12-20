import time
from .config import PRIVATE
from .import_jobs import claim_or_check_quote_engine_lease, release_quote_engine_lease, run_import_job_once


def run_once():
    return run_import_job_once(private_dir=PRIVATE)


if __name__=='__main__':
    import threading, os
    def price_loop():
        from .market import discover, run_quote_once
        from .db import Session, Setting, now
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        last_discovery=0
        worker_holder = f'worker-{os.getpid()}'
        try:
            while True:
                try:
                    if not claim_or_check_quote_engine_lease(worker_holder, kind='standalone_worker'):
                        # Either API live quote engine owns the lease or DB lease check failed (fail-closed)
                        time.sleep(5)
                        continue
                    if time.monotonic()-last_discovery>60:
                        discover();last_discovery=time.monotonic()
                    run_quote_once()
                    with Session.begin() as s:
                        hb = {'heartbeat': now().isoformat(), 'holder': worker_holder, 'kind': 'standalone_worker'}
                        s.execute(
                            pg_insert(Setting)
                            .values(key='quote_worker', value=hb)
                            .on_conflict_do_update(index_elements=[Setting.key], set_={'value': hb})
                        )
                    time.sleep(2)
                except Exception as exc:
                    print('Price worker retry: '+type(exc).__name__,flush=True);time.sleep(10)
        finally:
            release_quote_engine_lease(worker_holder)
    if os.environ.get('AUTO_QUOTES','true').lower()=='true':
        threading.Thread(target=price_loop,daemon=True,name='quote-worker').start()
    print('Import worker ready.',flush=True)
    while True:
        try:
            if not run_once(): time.sleep(2)
        except Exception as e:
            print(f'Worker retry: {type(e).__name__}',flush=True);time.sleep(5)
