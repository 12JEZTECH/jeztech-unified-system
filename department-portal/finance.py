from datetime import date
from decimal import Decimal
from typing import Literal
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
DDL="""CREATE TABLE IF NOT EXISTS department_portal.gl_accounts(institution text, code text, name text NOT NULL, kind text NOT NULL CHECK(kind IN ('asset','liability','equity','revenue','expense')), cash boolean NOT NULL DEFAULT false, PRIMARY KEY(institution,code));
CREATE TABLE IF NOT EXISTS department_portal.gl_periods(institution text, start_date date, end_date date NOT NULL, closed boolean DEFAULT false, PRIMARY KEY(institution,start_date), CHECK(end_date>=start_date));
CREATE TABLE IF NOT EXISTS department_portal.gl_journals(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL, reference text NOT NULL, posting_date date NOT NULL, description text NOT NULL, created_by bigint NOT NULL, created_at timestamptz DEFAULT now(), UNIQUE(institution,reference), UNIQUE(institution,id));
CREATE TABLE IF NOT EXISTS department_portal.gl_lines(institution text NOT NULL,journal_id bigint NOT NULL,code text NOT NULL,debit numeric(16,2) NOT NULL,credit numeric(16,2) NOT NULL, FOREIGN KEY(institution,journal_id) REFERENCES department_portal.gl_journals(institution,id),FOREIGN KEY(institution,code) REFERENCES department_portal.gl_accounts(institution,code),CHECK((debit>0 AND credit=0) OR (credit>0 AND debit=0)));
CREATE TABLE IF NOT EXISTS department_portal.gl_budget(institution text,period_start date,code text,amount numeric(16,2) NOT NULL CHECK(amount>=0),PRIMARY KEY(institution,period_start,code),FOREIGN KEY(institution,period_start) REFERENCES department_portal.gl_periods(institution,start_date),FOREIGN KEY(institution,code) REFERENCES department_portal.gl_accounts(institution,code));"""
class Account(BaseModel):
    code:str=Field(min_length=1,max_length=30)
    name:str=Field(min_length=1,max_length=200)
    kind:Literal['asset','liability','equity','revenue','expense']
    cash:bool=False
class Period(BaseModel):
    start_date:date
    end_date:date
class Line(BaseModel):
    code:str
    debit:Decimal=Field(default=0,ge=0,max_digits=16,decimal_places=2)
    credit:Decimal=Field(default=0,ge=0,max_digits=16,decimal_places=2)
class Journal(BaseModel):
    reference:str=Field(min_length=1,max_length=100)
    posting_date:date
    description:str=Field(min_length=1,max_length=300)
    lines:list[Line]=Field(min_length=2,max_length=100)
class Budget(BaseModel):
    period_start:date
    code:str
    amount:Decimal=Field(ge=0,max_digits=16,decimal_places=2)
def install(app,db,session):
    def auth(req,write=False):
        a=session(req)
        if a['department']!='Finance' or a['role'] not in {'Finance Officer','Bursar','Accountant','Cashier','Auditor'}: raise HTTPException(403,'Finance access required')
        if write and a['role'] not in {'Finance Officer','Bursar','Accountant'}: raise HTTPException(403,'Accounting permission required')
        return a
    def audit(c,a,action):
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,'Finance')",(a['id'],action))
    def lock(c,i): c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",('finance:'+i,))
    @app.get('/api/finance/accounts')
    def accounts(req:Request):
        a=auth(req)
        with db() as c:return c.execute("SELECT code,name,kind,cash FROM department_portal.gl_accounts WHERE institution=%s ORDER BY code",(a['institution'],)).fetchall()
    @app.post('/api/finance/accounts')
    def account(b:Account,req:Request):
        a=auth(req,True)
        if b.cash and b.kind!='asset':raise HTTPException(422,'Cash must be an asset')
        with db() as c:
            c.execute("INSERT INTO department_portal.gl_accounts VALUES(%s,%s,%s,%s,%s)",(a['institution'],b.code,b.name,b.kind,b.cash))
            audit(c,a,'gl_account_created')
        return {'ok':True}
    @app.post('/api/finance/periods')
    def period(b:Period,req:Request):
        a=auth(req,True);i=a['institution']
        with db() as c:
            lock(c,i)
            if b.end_date<b.start_date or c.execute("SELECT 1 FROM department_portal.gl_periods WHERE institution=%s AND start_date<=%s AND end_date>=%s",(i,b.end_date,b.start_date)).fetchone():raise HTTPException(422,'Invalid or overlapping period')
            c.execute("INSERT INTO department_portal.gl_periods(institution,start_date,end_date) VALUES(%s,%s,%s)",(i,b.start_date,b.end_date));audit(c,a,'gl_period_created')
        return {'ok':True}
    @app.post('/api/finance/journals')
    def journal(b:Journal,req:Request):
        a=auth(req,True);i=a['institution']
        if any((l.debit>0)==(l.credit>0) for l in b.lines) or sum(l.debit for l in b.lines)!=sum(l.credit for l in b.lines):raise HTTPException(422,'Journal must balance with one positive side per line')
        with db() as c:
            lock(c,i)
            if not c.execute("SELECT 1 FROM department_portal.gl_periods WHERE institution=%s AND NOT closed AND %s BETWEEN start_date AND end_date",(i,b.posting_date)).fetchone():raise HTTPException(422,'Open period required')
            codes={r['code'] for r in c.execute("SELECT code FROM department_portal.gl_accounts WHERE institution=%s",(i,)).fetchall()}
            if any(l.code not in codes for l in b.lines):raise HTTPException(422,'Unknown account')
            if c.execute("SELECT 1 FROM department_portal.gl_journals WHERE institution=%s AND reference=%s",(i,b.reference)).fetchone():raise HTTPException(409,'Duplicate reference')
            j=c.execute("INSERT INTO department_portal.gl_journals(institution,reference,posting_date,description,created_by) VALUES(%s,%s,%s,%s,%s) RETURNING id",(i,b.reference,b.posting_date,b.description,a['id'])).fetchone()['id']
            for l in b.lines:c.execute("INSERT INTO department_portal.gl_lines VALUES(%s,%s,%s,%s,%s)",(i,j,l.code,l.debit,l.credit))
            audit(c,a,'gl_journal_posted')
        return {'id':j}
    @app.post('/api/finance/budget')
    def budget(b:Budget,req:Request):
        a=auth(req,True);i=a['institution']
        with db() as c:
            lock(c,i)
            if not c.execute("SELECT 1 FROM department_portal.gl_periods WHERE institution=%s AND start_date=%s AND NOT closed",(i,b.period_start)).fetchone():raise HTTPException(422,'Open period required')
            c.execute("INSERT INTO department_portal.gl_budget VALUES(%s,%s,%s,%s) ON CONFLICT(institution,period_start,code) DO UPDATE SET amount=excluded.amount",(i,b.period_start,b.code,b.amount));audit(c,a,'gl_budget_updated')
        return {'ok':True}
    @app.get('/api/finance/reports')
    def reports(req:Request,start:date,end:date):
        a=auth(req);i=a['institution']
        if end<start:raise HTTPException(422,'Invalid dates')
        with db() as c:
            rows=c.execute("""SELECT a.code,a.name,a.kind,a.cash,COALESCE(SUM(l.debit) FILTER(WHERE j.posting_date BETWEEN %s AND %s),0) debit,COALESCE(SUM(l.credit) FILTER(WHERE j.posting_date BETWEEN %s AND %s),0) credit,COALESCE(SUM(l.debit-l.credit) FILTER(WHERE j.posting_date<=%s),0) closing FROM department_portal.gl_accounts a LEFT JOIN department_portal.gl_lines l ON l.institution=a.institution AND l.code=a.code LEFT JOIN department_portal.gl_journals j ON j.institution=l.institution AND j.id=l.journal_id WHERE a.institution=%s GROUP BY a.code,a.name,a.kind,a.cash ORDER BY a.code""",(start,end,start,end,end,i)).fetchall()
            budgets=c.execute("SELECT b.code,b.amount FROM department_portal.gl_budget b JOIN department_portal.gl_periods p ON p.institution=b.institution AND p.start_date=b.period_start WHERE b.institution=%s AND p.start_date=%s AND p.end_date=%s",(i,start,end)).fetchall()
        return {'basis':'accrual','currency':'KES','trial_balance':rows,'financial_performance':[r for r in rows if r['kind'] in ('revenue','expense')],'financial_position':[r for r in rows if r['kind'] in ('asset','liability','equity')],'cumulative_surplus':sum(-r['closing'] for r in rows if r['kind'] in ('revenue','expense')),'budget':budgets,'cash_net_movement':sum(r['debit']-r['credit'] for r in rows if r['cash']),'limitations':'Draft reports; cash flow classification, disclosures and comparative statements require additional implementation.'}

# Learner fee subledger: append-only entries, independent of general ledger posting.
DDL += """CREATE TABLE IF NOT EXISTS department_portal.fee_entries(
 institution text NOT NULL, admission text NOT NULL, reference text NOT NULL,
 kind text NOT NULL CHECK(kind IN ('OPENING','INVOICE','PAYMENT','CREDIT','DEBIT_ADJUSTMENT')),
 amount numeric(16,2) NOT NULL CHECK(amount>0), posting_date date NOT NULL,
 created_by bigint NOT NULL, created_at timestamptz DEFAULT now(),
 PRIMARY KEY(institution,reference));"""
class FeeEntry(BaseModel):
    admission:str=Field(min_length=1,max_length=80)
    reference:str=Field(min_length=1,max_length=100)
    kind:Literal['OPENING','INVOICE','PAYMENT','CREDIT','DEBIT_ADJUSTMENT']
    amount:Decimal=Field(gt=0,max_digits=16,decimal_places=2)
    posting_date:date
def install_fees(app,db,session):
    import os,hmac,json
    def statement(c,i,admission):
        if not c.execute("SELECT 1 FROM department_portal.learner_profiles WHERE institution=%s AND admission=%s",(i,admission)).fetchone():raise HTTPException(404,'Learner not found')
        rows=c.execute("SELECT kind,SUM(amount) amount FROM department_portal.fee_entries WHERE institution=%s AND admission=%s AND posting_date<=CURRENT_DATE GROUP BY kind",(i,admission)).fetchall()
        if not rows:raise HTTPException(404,'No verified fee entries')
        v={r['kind']:r['amount'] for r in rows}
        opening=v.get('OPENING',Decimal(0)); billed=v.get('INVOICE',Decimal(0)); paid=v.get('PAYMENT',Decimal(0)); adjustments=v.get('DEBIT_ADJUSTMENT',Decimal(0))-v.get('CREDIT',Decimal(0))
        return {'opening':str(opening),'billed':str(billed),'paid':str(paid),'adjustments':str(adjustments),'balance':str(opening+billed+adjustments-paid),'currency':'KES','as_of':date.today().isoformat(),'source':'Finance learner subledger','institution':i,'admission':admission}
    @app.post('/api/finance/fee-entries')
    def entry(b:FeeEntry,req:Request):
        a=session(req);i=a['institution']
        if a['department']!='Finance' or a['role'] not in {'Bursar','Accountant','Finance Officer'}:raise HTTPException(403,'Finance posting permission required')
        if b.posting_date>date.today():raise HTTPException(422,'Future posting date')
        with db() as c:
            if not c.execute("SELECT 1 FROM department_portal.learner_profiles WHERE institution=%s AND admission=%s",(i,b.admission)).fetchone():raise HTTPException(404,'Learner not found')
            if not c.execute("INSERT INTO department_portal.fee_entries(institution,admission,reference,kind,amount,posting_date,created_by) VALUES(%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING reference",(i,b.admission,b.reference,b.kind,b.amount,b.posting_date,a['id'])).fetchone():raise HTTPException(409,'Duplicate reference')
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,'fee_entry_posted','Finance')",(a['id'],))
        return {'saved':True}
    @app.get('/api/finance/learner-fees')
    def fees(req:Request,admission:str):
        a=session(req)
        if a['department']!='Finance':raise HTTPException(403,'Finance access required')
        with db() as c:return statement(c,a['institution'],admission)
    @app.get('/api/integration/learner-fees')
    def integration(req:Request,institution:str,admission:str):
        try: keys=json.loads(os.environ.get('FEE_INTEGRATION_KEYS','{}'))
        except ValueError:raise HTTPException(503,'Integration unavailable')
        key=keys.get(institution,'') if isinstance(keys,dict) else ''
        if not isinstance(key,str) or len(key)<32 or not hmac.compare_digest(req.headers.get('Authorization','').encode(),('Bearer '+key).encode()):raise HTTPException(403,'Integration access denied')
        with db() as c:return statement(c,institution,admission)
