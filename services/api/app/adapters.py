import csv, io
from collections import defaultdict
from decimal import Decimal as D
from .domain import FIELDS
from .statement_detector import has_explicit_tz_marker

def normalize_generic(rows):
    result=[]
    for i,row in enumerate(rows,2):
        r={k:str(row.get(k,'') if row.get(k) is not None else '') for k in FIELDS}
        raw_oa = r['occurred_at'].strip()
        is_explicit = has_explicit_tz_marker(raw_oa)
        ev = {
            'row': i,
            'raw': {str(k): str(v) for k, v in row.items()},
            'raw_occurred_at': raw_oa,
            'has_explicit_tz': is_explicit,
        }
        if not is_explicit and raw_oa:
            ev['raw_local_dt'] = raw_oa
        r['evidence'] = ev
        result.append(r)
    return result

def parse_file(path, currency, platform=None):
    suffix=path.suffix.lower(); notes=[]
    if suffix=='.csv':
        from .ingestion.ibkr_csv import is_ibkr_activity_csv
        if is_ibkr_activity_csv(path, suffix):
            raise ValueError(
                '检测到 IBKR 官方活动账单多段 CSV（含交易、股息、代扣税与现金报告分段）。'
                '旧版标准单表模板入口不支持多段结构，请改用「交易管理 → 导入批次」页面上方的「导入草稿与核对台（上传为草稿）」完整解析并核平现金余额。'
            )
        blob=path.read_bytes()
        try: text=blob.decode('utf-8-sig')
        except UnicodeDecodeError: text=blob.decode('gb18030')
        dialect=csv.Sniffer().sniff(text[:8192],delimiters=',;\t')
        rows=list(csv.DictReader(io.StringIO(text),dialect=dialect))
        if len(rows)>10000: raise ValueError('第一版单批最多10,000行。')
        return {'rows':normalize_generic(rows),'notes':['标准列模板；请核对账户、时区和费用。'],'raw_text':text[:16000]}
    if suffix=='.xlsx':
        from openpyxl import load_workbook
        wb=load_workbook(path,read_only=True,data_only=False)
        try:
            sheet=wb.active
            if sheet.max_row>10001: raise ValueError('第一版单批最多10,000行。')
            values=sheet.iter_rows(values_only=True); header=next(values)
            rows=[dict(zip(header,line)) for line in values if any(v is not None for v in line)]
            return {'rows':normalize_generic(rows),'notes':['读取首张工作表；公式不会执行。'],'raw_text':''}
        finally: wb.close()
    if suffix=='.pdf':
        import pdfplumber
        from .moomoo_pdf import is_moomoo_english_statement, parse_moomoo_english_statement_pages
        with pdfplumber.open(path) as pdf:
            if len(pdf.pages)>40: raise ValueError('第一版 PDF 最多40页，请分批上传。')
            page_texts=[p.extract_text() or '' for p in pdf.pages]
            raw='\n'.join(page_texts)
            if is_moomoo_english_statement(page_texts):
                mm_payload = parse_moomoo_english_statement_pages(page_texts, account_currency=currency)
                # Do NOT attach full raw personal statement header/body to payload unnecessarily
                return mm_payload
            records=[]
            for page_no,page in enumerate(pdf.pages,1):
                for table in page.extract_tables():
                    if not table: continue
                    clean=[[ ''.join((x or '').splitlines()).strip() for x in line] for line in table]
                    header=clean[0]
                    if '交易账户余额单位' not in header or '关联订单id' not in header: continue
                    for line in clean[1:]:
                        if line==header: continue
                        r=dict(zip(header,line));r['_page']=page_no;records.append(r)
            if records:
                control={};previous={}
                for r in sorted(records,key=lambda x:(x['时间'],x['id'])):
                    sym=r['交易账户余额单位'];balance=D(r['交易账户余额']);delta=D(r['交易账户余额变动'])
                    if sym in previous and abs(previous[sym]+delta-balance)>D('1e-8'):
                        raise ValueError('PDF 内余额不连续，可能缺页或缺行，请核对完整账单。')
                    previous[sym]=balance;control[sym]=str(balance)
                orders=defaultdict(list);rows=[]
                for r in records:
                    if r['账单类型']=='划转':
                        delta=D(r['交易账户余额变动'])
                        raw_wall=r['时间'].strip()
                        raw_local=raw_wall.replace(' ','T')
                        rows.append({'source_id':r['id'],'occurred_at':raw_local+'+08:00',
                          'kind':'DEPOSIT' if delta>0 else 'WITHDRAWAL','symbol':r['交易账户余额单位'],
                          'currency':r['交易账户余额单位'],'quantity':str(abs(delta)),'price':'1','fee':'0',
                          'fee_currency':r['交易账户余额单位'],
                          'evidence':{'page':r['_page'],'raw':r,'raw_occurred_at':raw_wall,'has_explicit_tz':False,'raw_local_dt':raw_local}})
                    elif r['账单类型']=='币币': orders[r['关联订单id']].append(r)
                    else: raise ValueError('PDF含未支持的账单类型，请使用标准模板核对。')
                for order,legs in orders.items():
                    if len(legs)!=2: raise ValueError(f'订单{order}不止两条币种腿，需人工核对。')
                    cash=next((l for l in legs if l['交易账户余额单位']==currency),None)
                    asset=next((l for l in legs if l['交易账户余额单位']!=currency),None)
                    if not cash or not asset: raise ValueError('交易币种与账户报价币不一致。')
                    q=D(asset['数量']);p=D(asset['成交价']);f=-D(asset['手续费'])
                    kind='BUY' if D(cash['交易账户余额变动'])<0 else 'SELL'
                    if abs(q*p-abs(D(cash['交易账户余额变动'])))>D('1e-8') or D(cash['手续费'])!=0:
                        raise ValueError('成交金额/费用无法与现金腿对齐，请人工核对。')
                    expected=q-f if kind=='BUY' else -q-f
                    difference=D(asset['交易账户余额变动'])-expected
                    if abs(difference)>D('1e-8'):
                        raise ValueError('资产腿数量、费用与余额变动不一致，请人工核对。')
                    if difference:
                        notes.append(f'订单 {order}：原账单资产变动与数量减费用相差 {difference}，在末位精度范围内；按数量与明确费用入账，保留原文。')
                    raw_wall=asset['时间'].strip()
                    raw_local=raw_wall.replace(' ','T')
                    rows.append({'source_id':order,'occurred_at':raw_local+'+08:00','kind':kind,
                      'symbol':asset['交易账户余额单位'],'currency':currency,'quantity':str(q),'price':str(p),
                      'fee':str(f),'fee_currency':asset['手续费单位'],
                      'evidence':{'page':asset['_page'],'raw_legs':legs,'raw_occurred_at':raw_wall,'has_explicit_tz':False,'raw_local_dt':raw_local}})
                notes+=['识别为 OKX 统一交易账单，两币种腿已合并为一次交易。',
                  '划转相对当前交易子账户记作流入/流出；不能据此推断全平台净投入。',
                  '原 PDF 时间未显式标注时区，暂按北京时间（Asia/Shanghai / +08:00）预览，请在核对页确认原文件时区。']
                max_wall=max(r['时间'].strip() for r in records).replace(' ','T')
                return {'rows':rows,'notes':notes,'raw_text':raw[:24000],
                  'closing_balances':control,'closing_at':max_wall+'+08:00',
                  'raw_closing_at':max_wall,'closing_has_explicit_tz':False,
                  'requires_timezone_confirm':True,'timezone_confirmed':False,
                  'timezone_offset':'+08:00','timezone_iana':'Asia/Shanghai',
                  'statement_summary':{'parser':'okx_unified_pdf','detected_platform':'OKX','recommended_mode':'ledger',
                    'timezone_detection':{'offset':'+08:00','iana':'Asia/Shanghai','confidence':'medium','source':'okx_pdf_default',
                      'auto_confirm':False,'reasons':['OKX 统一交易账单 PDF 未显式标注时区，暂按 Asia/Shanghai（+08:00）预览，请人工核实。'],'dst_issues':[]}}}
            return {'rows':[],'notes':['未匹配已验证的交易表格。请对照原文手工补录，或上传标准CSV/XLSX；资金账单不推测为买卖。'],'raw_text':raw[:24000]}
    if suffix in {'.png','.jpg','.jpeg','.webp'}:
        from PIL import Image
        with Image.open(path) as im:
            if im.width*im.height>40_000_000: raise ValueError('图片超过40MP限制。')
        return {'rows':[],'notes':['图片已保存供原图核对。本版不自动下载OCR模型，请对照原图补录或使用标准表格。'],'raw_text':''}
    raise ValueError('当前支持CSV、XLSX、PDF、PNG/JPG/WebP。ZIP请先解压后上传账单。')

