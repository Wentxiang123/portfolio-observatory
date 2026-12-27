"""Verify the local project cluster before starting services or upgrading."""
import argparse
from pathlib import Path
from urllib.parse import urlsplit


def check_target(url):
    target = urlsplit(url)
    if (target.scheme not in {'postgresql', 'postgresql+psycopg'}
            or target.hostname != '127.0.0.1' or target.port != 55432
            or target.username != 'portfolio_owner' or target.path != '/portfolio'
            or target.query or target.fragment):
        raise ValueError('Expected the project database portfolio on 127.0.0.1:55432.')
    return target


def main():
    import psycopg
    from alembic.script import ScriptDirectory
    from app.config import DATABASE_URL, PRIVATE, ROOT

    parser = argparse.ArgumentParser()
    parser.add_argument('--before-upgrade', action='store_true')
    args = parser.parse_args()
    target = check_target(DATABASE_URL)
    from urllib.parse import unquote
    with psycopg.connect(host=target.hostname, hostaddr=target.hostname, port=target.port,
                         user=target.username, password=unquote(target.password or ''),
                         dbname='postgres' if args.before_upgrade else 'portfolio',
                         connect_timeout=4, options='-c default_transaction_read_only=on') as conn:
        directory = conn.execute('SHOW data_directory').fetchone()[0]
        if Path(directory).resolve() != (PRIVATE / 'postgres').resolve():
            raise ValueError('Unexpected PostgreSQL data directory.')
        if not args.before_upgrade:
            head = ScriptDirectory(str(ROOT / 'migrations')).get_current_head()
            rows = conn.execute('SELECT version_num FROM public.alembic_version').fetchall()
            if rows != [(head,)]:
                current = ','.join(str(r[0]) for r in rows) if rows else 'none'
                raise ValueError(
                    f'Schema mismatch (db={current}, repo_head={head}). '
                    'Back up and run scripts/setup.ps1 to upgrade.'
                )


if __name__ == '__main__':
    try:
        main()
    except ValueError as exc:
        raise SystemExit(f'Local database check failed: {exc}') from None
    except Exception as exc:
        raise SystemExit(f'Local database check failed ({type(exc).__name__}). Verify cluster, credentials and migration head.') from None
