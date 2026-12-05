import argparse
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import requests

from hw4 import days_of, make_report, open_cache, refresh, variant_info


def xml_rate(day, currency, rate):
    nominal = 100 if currency == 'JPY' else 1
    value = Decimal(rate) * nominal
    return (f'<ValCurs Date="{day:%d.%m.%Y}"><Valute>'
            f'<CharCode>{currency}</CharCode><Nominal>{nominal}</Nominal>'
            f'<Value>{str(value).replace(".", ",")}</Value>'
            f'<VunitRate>{str(rate).replace(".", ",")}</VunitRate>'
            '</Valute></ValCurs>').encode()


def run_checks(variant, real_data=False):
    start, currency = variant_info(variant)
    days = days_of(start, 7)
    chosen = days[3].isoformat()
    if real_data:
        from hw4 import payments
        rows = payments(start, 7)
    else:
        rows = [[day.isoformat(), 5, 3, 30000 + i * 100] for i, day in enumerate(days)]
    calls = Counter()
    responses = {}
    failure = 503
    original_get = requests.get

    def get(url, params, timeout):
        day = datetime.strptime(params['date_req'], '%d/%m/%Y').date()
        calls[day.isoformat()] += 1
        response = requests.Response()
        if day.isoformat() == chosen and failure:
            response.status_code = failure
            return response
        if real_data:
            response = original_get(url, params=params, timeout=timeout)
        else:
            response.status_code = 200
            response._content = xml_rate(day, currency, Decimal('2.5'))
        if response.status_code == 200:
            responses[day.isoformat()] = response.content
        return response

    def count(db):
        return db.execute('SELECT count(*) FROM rates').fetchone()[0]

    def check_rubles(report):
        assert len(report) == 7
        assert [row[:4] for row in report] == rows

    with patch('requests.get', side_effect=get), closing(open_cache(':memory:')) as db:
        first = make_report(rows, currency, db)
        check_rubles(first)
        assert first[3][8:] == ['', 'HTTP 503']
        assert all(row[8] for i, row in enumerate(first) if i != 3)
        assert calls[chosen] == 3 and sum(calls.values()) == 9 and count(db) == 6
        print(f'503 {chosen}: запросов за день 3, всего 9, записей 6, строк отчёта 7')

        failure = None
        calls.clear()
        second = make_report(rows, currency, db)
        check_rubles(second)
        assert calls == {chosen: 1} and count(db) == 7
        assert all(row[8] and not row[9] for row in second)
        print(f'Восстановление {chosen}: запросов 1, записей 7, пропусков 0')

        calls.clear()
        third = make_report(rows, currency, db)
        assert second == third and not calls and count(db) == 7
        print('Повтор: запросов 0, записей 7, отчёт совпадает')

        old_rate = Decimal(third[3][7])
        new_rate = old_rate * 2
        with tempfile.TemporaryDirectory() as folder:
            xml = Path(folder) / 'rate.xml'
            root = ET.fromstring(responses[chosen])
            for item in root.findall('Valute'):
                if item.findtext('CharCode') == currency:
                    nominal = Decimal(item.findtext('Nominal'))
                    item.find('Value').text = format(new_rate * nominal, 'f').replace('.', ',')
                    unit = item.find('VunitRate')
                    if unit is None:
                        unit = ET.SubElement(item, 'VunitRate')
                    unit.text = format(new_rate, 'f').replace('.', ',')
                    break
            ET.ElementTree(root).write(xml, encoding='utf-8', xml_declaration=True)
            refresh(db, chosen, currency, xml)
        updated = make_report(rows, currency, db)
        check_rubles(updated)
        assert updated[:3] == third[:3] and updated[4:] == third[4:]
        assert Decimal(updated[3][7]) == new_rate and updated[3][6] == third[3][6]
        assert Decimal(updated[3][8]) == (Decimal(rows[3][3]) / 100 / new_rate).quantize(Decimal('0.01'), rounding='ROUND_HALF_UP')
        assert count(db) == 7 and not calls
        assert db.execute('SELECT count(*) FROM rates WHERE request_day=? AND currency=?', (chosen, currency)).fetchone()[0] == 1
        print(f'Исправление {chosen}: {third[3][8]} -> {updated[3][8]} {currency}; одна запись, остальные строки и рубли прежние')

    failure = 403
    calls.clear()
    with patch('requests.get', side_effect=get), closing(open_cache(':memory:')) as db:
        fourth = make_report(rows, currency, db)
        check_rubles(fourth)
        assert fourth[3][8:] == ['', 'HTTP 403']
        assert all(row[8] for i, row in enumerate(fourth) if i != 3)
        assert calls[chosen] == 1 and sum(calls.values()) == 7 and count(db) == 6
        print(f'403 {chosen}: запросов за день 1, всего 7, записей 6, строк отчёта 7')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--variant', type=int, required=True)
    parser.add_argument('--real', action='store_true')
    args = parser.parse_args()
    run_checks(args.variant, args.real)
