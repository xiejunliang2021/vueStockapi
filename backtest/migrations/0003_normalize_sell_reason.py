from django.db import migrations


def normalize_sell_reasons(apps, schema_editor):
    TradeLog = apps.get_model('backtest', 'TradeLog')
    db_alias = schema_editor.connection.alias

    TradeLog.objects.using(db_alias).filter(sell_reason='止盈').update(sell_reason='take_profit')
    TradeLog.objects.using(db_alias).filter(sell_reason='止损').update(sell_reason='stop_loss')
    TradeLog.objects.using(db_alias).filter(sell_reason__startswith='超期').update(sell_reason='timeout')
    TradeLog.objects.using(db_alias).filter(sell_reason='超时').update(sell_reason='timeout')


class Migration(migrations.Migration):

    dependencies = [
        ('backtest', '0002_portfoliobacktest_annual_return_and_more'),
    ]

    operations = [
        migrations.RunPython(normalize_sell_reasons, reverse_code=migrations.RunPython.noop),
    ]
