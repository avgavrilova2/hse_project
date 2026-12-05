import argparse
import csv
import json
import logging
import os
import platform
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager, closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from statistics import median

CBR_URL = 'https://www.cbr.ru/scripts/XML_daily.asp'
PG_SQL = """
SELECT CAST(paid_at AT TIME ZONE 'UTC' AS date) AS day,
       count(*) AS attempts,
       count(*) FILTER (WHERE status = 'success') AS successful,
       CAST(coalesce(sum(amount) FILTER (WHERE status = 'success'), 0) * 100 AS bigint)
FROM prime.payments
WHERE paid_at >= :start AND paid_at < :end
GROUP BY 1 ORDER BY 1
"""
CH_SQL = """
SELECT toDate(paid_at, 'UTC') AS day,
       count() AS attempts,
       countIf(status = 'success') AS successful,
       toInt64(sumIf(amount, status = 'success') * 100)
FROM prime.payments
WHERE paid_at >= {start:DateTime('UTC')} AND paid_at < {end:DateTime('UTC')}
GROUP BY day ORDER BY day
"""


def variant_info(variant):
    if variant < 1:
        raise ValueError('Номер варианта должен быть положительным')
    return date(2025, 4, 7) + timedelta(days=variant - 1), ['USD', 'CNY', 'JPY'][(variant - 1) % 3]


def days_of(start, days):
    return [start + timedelta(days=i) for i in range(days)]


def normalize(rows, start, days):
    data = {str(day): (int(a), int(s), int(r)) for day, a, s, r in rows}
    return [[day.isoformat(), *data.get(day.isoformat(), (0, 0, 0))] for day in days_of(start, days)]


@contextmanager
def connect(source):
    from dotenv import load_dotenv
    load_dotenv()
    if source == 'pg':
        from sqlalchemy import create_engine, text
        engine = create_engine(os.environ['PRIME_DSN'])
        try:
            with engine.connect() as conn:
                yield lambda start, end: conn.execute(text(PG_SQL), {'start': start, 'end': end}).fetchall()
        finally:
            engine.dispose()
    else:
        import clickhouse_connect
        client = clickhouse_connect.get_client(
            host=os.environ['CH_HOST'], port=int(os.environ['CH_PORT']),
            username=os.environ.get('CH_USER') or os.environ['CH_USERNAME'],
            password=os.environ['CH_PASSWORD'], secure=True,
            database=os.environ.get('CH_DATABASE', 'prime'))
        try:
            yield lambda start, end: client.query(CH_SQL, parameters={'start': start, 'end': end}).result_rows
        finally:
            client.close()


def bounds(start, days):
    first = datetime.combine(start, datetime.min.time(), timezone.utc)
    return first, first + timedelta(days=days)


def db_error(source, exc):
    # Не выводим текст исключения драйвера: он может содержать DSN.
    logging.error('%s: %s', source, type(exc).__name__)
    raise SystemExit(f'Ошибка {source}: {type(exc).__name__}') from None


def payments(start, days):
    try:
        with connect('pg') as query:
            rows = query(*bounds(start, days))
    except Exception as exc:
        db_error('pg', exc)
    return normalize(rows, start, days)


def open_cache(path):
    db = sqlite3.connect(path)
    db.execute('''CREATE TABLE IF NOT EXISTS rates (
        request_day TEXT, currency TEXT, rate_day TEXT, rate TEXT,
        PRIMARY KEY (request_day, currency))''')
    return db


def parse_rate(xml, currency):
    root = ET.fromstring(xml)
    rate_day = datetime.strptime(root.attrib['Date'], '%d.%m.%Y').date().isoformat()
    for item in root.findall('Valute'):
        if item.findtext('CharCode') == currency:
            value = Decimal(item.findtext('Value').replace(',', '.'))
            nominal = Decimal(item.findtext('Nominal'))
            unit = item.findtext('VunitRate')
            rate = Decimal(unit.replace(',', '.')) if unit else value / nominal
            if not rate.is_finite() or rate <= 0 or nominal <= 0:
                raise ValueError('Некорректный курс')
            return rate_day, str(rate)
    raise ValueError('Валюта отсутствует в XML')


def fetch_rate(day, currency):
    import requests
    for attempt in range(1, 4):
        retry = False
        try:
            response = requests.get(CBR_URL, params={'date_req': date.fromisoformat(day).strftime('%d/%m/%Y')}, timeout=5)
            if response.status_code == 200:
                return parse_rate(response.content, currency), ''
            error = f'HTTP {response.status_code}'
            retry = response.status_code == 429 or 500 <= response.status_code < 600
        except (requests.Timeout, requests.ConnectionError) as exc:
            error = type(exc).__name__
            retry = True
        except (requests.RequestException, ET.ParseError, ValueError, KeyError, TypeError, ArithmeticError, AttributeError) as exc:
            error = type(exc).__name__
        logging.warning('ЦБ %s %s: %s, попытка %s', day, currency, error, attempt)
        if not retry or attempt == 3:
            return None, error
        time.sleep(1)


def save_rate(db, day, currency, rate):
    db.execute('''INSERT INTO rates VALUES (?, ?, ?, ?)
        ON CONFLICT(request_day, currency) DO UPDATE SET
        rate_day = excluded.rate_day, rate = excluded.rate''', (day, currency, *rate))
    db.commit()


def get_rate(db, day, currency):
    cached = db.execute('SELECT rate_day, rate FROM rates WHERE request_day=? AND currency=?', (day, currency)).fetchone()
    if cached is not None:
        return cached, ''
    rate, error = fetch_rate(day, currency)
    if rate is not None:
        save_rate(db, day, currency, rate)
    return rate, error


def make_report(rows, currency, db):
    report = []
    for day, attempts, successful, kopecks in rows:
        rate, error = get_rate(db, day, currency)
        rubles = Decimal(kopecks) / 100
        rate_day, unit = rate if rate is not None else ('', '')
        amount = (rubles / Decimal(unit)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP) if unit else ''
        report.append([day, attempts, successful, kopecks, f'{rubles:.2f}', currency, rate_day, unit, str(amount), error])
    return report


HEADER = ['day', 'attempts', 'successful', 'revenue_kopecks', 'revenue_rub', 'currency', 'rate_day', 'rub_per_unit', 'revenue_currency', 'error']


def print_report(rows):
    writer = csv.writer(sys.stdout)
    writer.writerow(HEADER)
    writer.writerows(rows)


def peak_mib():
    if sys.platform == 'win32':
        import psutil
        return psutil.Process().memory_info().peak_wset / 2**20
    import resource
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (2**20 if sys.platform == 'darwin' else 2**10)


def benchmark(source, start, days, repeats):
    times = []
    try:
        with connect(source) as query:
            first, last = bounds(start, days)
            query(first, last)
            for _ in range(repeats):
                before = time.perf_counter()
                rows = query(first, last)
                times.append((time.perf_counter() - before) * 1000)
    except Exception as exc:
        db_error(source, exc)
    return {'rows': normalize(rows, start, days), 'times': times,
            'median': median(times), 'peak_mib': peak_mib()}


def compare(variant, periods, repeats):
    from dotenv import load_dotenv
    from urllib.parse import urlsplit
    load_dotenv()
    start, _ = variant_info(variant)
    print('Python:', platform.platform(), platform.python_version())
    print('PostgreSQL:', urlsplit(os.environ.get('PRIME_DSN', '')).hostname)
    print('ClickHouse:', os.environ.get('CH_HOST'))
    for days in periods:
        results = []
        for source in ['pg', 'ch']:
            result = subprocess.run([sys.executable, str(Path(__file__).resolve()), '_bench',
                                     '--variant', str(variant), '--source', source, '--days', str(days),
                                     '--repeats', str(repeats)], capture_output=True, text=True)
            if result.returncode:
                print(result.stderr, file=sys.stderr, end='')
                raise SystemExit('Сравнение остановлено')
            results.append(json.loads(result.stdout))
        pg, ch = results
        for left, right in zip(pg['rows'], ch['rows']):
            if left != right:
                raise SystemExit(f'Расхождение {left[0]}: PostgreSQL {left[1:]}, ClickHouse {right[1:]}')
        print(f'\n{start} — {start + timedelta(days=days - 1)} ({days} дней)')
        print('Сверка:', len(pg['rows']), 'дней, совпадают; попыток:', sum(row[1] for row in pg['rows']))
        for name, result in zip(['PostgreSQL', 'ClickHouse'], results):
            print(f"{name}: повторы, мс = {[round(t, 2) for t in result['times']]}; "
                  f"медиана = {result['median']:.2f}; "
                  f"мин–макс = {min(result['times']):.2f}–{max(result['times']):.2f}; "
                  f"пик, МиБ = {result['peak_mib']:.2f}")


def refresh(db, day, currency, xml=None):
    if xml is not None:
        rate = parse_rate(Path(xml).read_bytes(), currency)
    else:
        rate, error = fetch_rate(day, currency)
        if rate is None:
            raise SystemExit(f'Курс не обновлён: {error}')
    save_rate(db, day, currency, rate)


def main():
    logging.basicConfig(level=logging.WARNING, format='%(asctime)s %(levelname)s %(message)s')
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ['report', 'compare', 'refresh', '_bench']:
        sub = commands.add_parser(name)
        sub.add_argument('--variant', type=int, required=True)
        if name in ['report', 'refresh']:
            sub.add_argument('--cache', default='rates.sqlite')
        if name == 'refresh':
            sub.add_argument('--day', type=date.fromisoformat, required=True)
            sub.add_argument('--xml')
        if name in ['compare', '_bench']:
            sub.add_argument('--repeats', type=int, default=5)
        if name == 'compare':
            sub.add_argument('--periods', type=int, nargs='+', default=[7, 30, 365])
        if name == '_bench':
            sub.add_argument('--source', choices=['pg', 'ch'], required=True)
            sub.add_argument('--days', type=int, required=True)
    args = parser.parse_args()
    if args.variant < 1:
        parser.error('variant должен быть положительным')
    start, currency = variant_info(args.variant)
    if args.command == 'report':
        rows = payments(start, 7)
        with closing(open_cache(args.cache)) as db:
            print_report(make_report(rows, currency, db))
    elif args.command == 'refresh':
        if args.day not in days_of(start, 7):
            parser.error('Дата должна быть в неделе варианта')
        with closing(open_cache(args.cache)) as db:
            refresh(db, args.day.isoformat(), currency, args.xml)
    elif args.command == 'compare':
        if args.repeats < 3 or any(days < 1 for days in args.periods):
            parser.error('Нужно не менее трёх повторов и положительное число дней')
        compare(args.variant, args.periods, args.repeats)
    else:
        print(json.dumps(benchmark(args.source, start, args.days, args.repeats)))


if __name__ == '__main__':
    main()
