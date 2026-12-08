import argparse
import json
from pathlib import Path
import sqlite3

from . import audit, coast, storage, wind_credit
from .input import InputError, identifier, integer, read


class JsonParser(argparse.ArgumentParser):
    def error(self, message):
        print(json.dumps({'error': 'INVALID_COMMAND_LINE', 'detail': message}, ensure_ascii=False))
        raise SystemExit(2)


class DemoInterruption(Exception):
    pass


def demo_event(db, entry, interrupt):
    command, data = entry['command'], entry['input']
    if interrupt and storage.event_at(db, data['scene'], data['tick'] + 1) is None:
        before = storage.show(db, data['scene'])

        def stop(_point):
            raise DemoInterruption

        try:
            coast.submit(db, command, data, fault=stop)
        except DemoInterruption:
            if storage.show(db, data['scene']) != before:
                raise sqlite3.DatabaseError('DEMO_ROLLBACK_MISMATCH')
    return coast.submit(db, command, data)


def demo(db):
    fixture = Path(__file__).resolve().parent.parent / 'fixtures'
    storage.init(db)
    results = {}
    for path in sorted(fixture.glob('*.json')):
        plan = read(path)
        receipts = [demo_event(db, entry, entry.get('interrupt_after_drift', False))
                    for entry in plan['events']]
        results[path.stem] = dict(receipts=receipts, final=storage.show(db, receipts[-1]['scene']))
    return dict(scenarios=results)


def main(argv=None):
    parser = JsonParser(description='潮脊沙账离线演练')
    parser.add_argument('--db', required=True, help='SQLite 数据库路径')
    subs = parser.add_subparsers(dest='command', required=True)
    for command in ('init', 'demo'):
        subs.add_parser(command)
    for command in ('load', 'profile', 'drift', 'roots', 'step',
                    'credit-open', 'credit-query', 'credit-sign', 'credit-redeem'):
        subs.add_parser(command).add_argument('--input', required=True, help='UTF-8 JSON 文件')
    for command in ('show', 'audit'):
        sub = subs.add_parser(command)
        sub.add_argument('--scene', required=True)
        if command == 'show':
            sub.add_argument('--revision', type=int)
    credit_show = subs.add_parser('credit-show')
    credit_show.add_argument('--book', required=True)
    args = parser.parse_args(argv)
    code = 0
    try:
        command = args.command
        if command in ('show', 'audit'):
            identifier(args.scene)
        if command == 'show' and args.revision is not None:
            integer(args.revision, 1, 257)
        if command == 'credit-show':
            identifier(args.book)
        if hasattr(args, 'input'):
            try:
                data = read(args.input)
            except OSError as exc:
                raise InputError('INPUT_FILE') from exc
        readonly = command in ('show', 'audit', 'credit-show', 'credit-query')
        with storage.connect(args.db, readonly=readonly) as db:
            if command == 'init':
                storage.init(db)
                result = {'schema_version': 1}
            elif command == 'show':
                db.execute('BEGIN')
                result = storage.show(db, args.scene, args.revision)
            elif command == 'audit':
                result = audit.run(db, args.scene)
                code = 0 if result['ok'] else 1
            elif command == 'demo':
                result = demo(db)
            elif command == 'credit-open':
                result = wind_credit.open_book(db, data)
            elif command == 'credit-query':
                result = wind_credit.query_book(db, data)
            elif command == 'credit-sign':
                result = wind_credit.sign_order(db, data)
            elif command == 'credit-redeem':
                result = wind_credit.redeem_order(db, data)
            elif command == 'credit-show':
                result = wind_credit.show_book(db, args.book)
            else:
                result = coast.submit(db, command, data)
    except (InputError, ValueError, RecursionError) as exc:
        code, result = 2, dict(error=str(exc))
    except (sqlite3.Error, OSError) as exc:
        code, result = 1, dict(error='STORAGE_FAILURE', detail=str(exc))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return code


if __name__ == '__main__':
    raise SystemExit(main())
