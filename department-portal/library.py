from datetime import date
from fastapi import HTTPException,Request
from pydantic import BaseModel,Field
DDL="""CREATE TABLE IF NOT EXISTS department_portal.library_books(institution text, accession text, title text NOT NULL, author text NOT NULL, isbn text, PRIMARY KEY(institution,accession));
CREATE TABLE IF NOT EXISTS department_portal.library_loans(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,accession text NOT NULL,admission text NOT NULL,issued_at timestamptz DEFAULT now(),due_date date NOT NULL,returned_at timestamptz,issued_by bigint NOT NULL,FOREIGN KEY(institution,accession) REFERENCES department_portal.library_books(institution,accession),FOREIGN KEY(institution,admission) REFERENCES department_portal.meal_learners(institution,admission));
CREATE UNIQUE INDEX IF NOT EXISTS library_open_loan ON department_portal.library_loans(institution,accession) WHERE returned_at IS NULL;"""
class Book(BaseModel):
    accession:str=Field(min_length=1,max_length=80)
    title:str=Field(min_length=1,max_length=300)
    author:str=Field(max_length=200)
    isbn:str=Field(default='',max_length=30)
class Loan(BaseModel):
    accession:str
    admission:str
    due_date:date
def install(app,db,session):
    def auth(req,write=False):
        a=session(req)
        if a['department']!='Library' or a['role'] not in {'Librarian','Library Assistant','Library Manager'}:raise HTTPException(403,'Library access required')
        return a
    def audit(c,a,action):
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,'Library')",(a['id'],action))
    @app.get('/api/library/books')
    def books(req:Request):
        a=auth(req)
        with db() as c:return c.execute("SELECT b.*,NOT EXISTS(SELECT 1 FROM department_portal.library_loans l WHERE l.institution=b.institution AND l.accession=b.accession AND l.returned_at IS NULL) available FROM department_portal.library_books b WHERE b.institution=%s ORDER BY title LIMIT 1000",(a['institution'],)).fetchall()
    @app.post('/api/library/books')
    def book(b:Book,req:Request):
        a=auth(req,True)
        with db() as c:
            r=c.execute("INSERT INTO department_portal.library_books VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING accession",(a['institution'],b.accession,b.title,b.author,b.isbn)).fetchone()
            if not r:raise HTTPException(409,'Accession already exists')
            audit(c,a,'library_book_added')
        return r
    @app.post('/api/library/loans')
    def issue(b:Loan,req:Request):
        a=auth(req,True);i=a['institution']
        with db() as c:
            if not c.execute("SELECT 1 FROM department_portal.meal_learners WHERE institution=%s AND admission=%s AND active",(i,b.admission)).fetchone():raise HTTPException(404,'Active learner required')
            if not c.execute("SELECT 1 FROM department_portal.library_books WHERE institution=%s AND accession=%s",(i,b.accession)).fetchone():raise HTTPException(404,'Book not found')
            if not c.execute("SELECT %s>=CURRENT_DATE AS valid",(b.due_date,)).fetchone()['valid']:raise HTTPException(422,'Invalid due date')
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(i+':library:'+b.accession,))
            reserved=c.execute("SELECT admission FROM department_portal.library_reservations WHERE institution=%s AND accession=%s AND closed_at IS NULL ORDER BY id LIMIT 1",(i,b.accession)).fetchone()
            if reserved and reserved['admission']!=b.admission:raise HTTPException(409,'Reserved for another learner')
            r=c.execute("INSERT INTO department_portal.library_loans(institution,accession,admission,due_date,issued_by) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(institution,accession) WHERE returned_at IS NULL DO NOTHING RETURNING id",(i,b.accession,b.admission,b.due_date,a['id'])).fetchone()
            if not r:raise HTTPException(409,'Book already issued')
            c.execute("UPDATE department_portal.library_reservations SET closed_at=now() WHERE institution=%s AND accession=%s AND admission=%s AND closed_at IS NULL",(i,b.accession,b.admission))
            audit(c,a,'library_book_issued')
        return r
    @app.get('/api/library/loans')
    def loans(req:Request):
        a=auth(req)
        with db() as c:return c.execute("SELECT id,accession,admission,issued_at,due_date,returned_at,(returned_at IS NULL AND due_date<CURRENT_DATE) overdue FROM department_portal.library_loans WHERE institution=%s ORDER BY id DESC LIMIT 1000",(a['institution'],)).fetchall()
    @app.post('/api/library/loans/{id}/return')
    def returned(id:int,req:Request):
        a=auth(req,True)
        with db() as c:
            r=c.execute("UPDATE department_portal.library_loans SET returned_at=now() WHERE institution=%s AND id=%s AND returned_at IS NULL RETURNING id",(a['institution'],id)).fetchone()
            if not r:raise HTTPException(409,'Open loan required')
            audit(c,a,'library_book_returned')
        return r

    @app.get('/api/library/clearance/{admission}')
    def clearance(admission:str,req:Request):
        a=session(req)
        if a['department'] not in {'Library','Administration','Finance'}:raise HTTPException(403,'Access denied')
        with db() as c:
            i=a['institution']
            if not c.execute("SELECT 1 FROM department_portal.meal_learners WHERE institution=%s AND admission=%s",(i,admission)).fetchone():raise HTTPException(404,'Learner not found')
            loans=c.execute("SELECT accession,due_date FROM department_portal.library_loans WHERE institution=%s AND admission=%s AND returned_at IS NULL",(i,admission)).fetchall()
            charges=c.execute("SELECT id,amount,reason FROM department_portal.library_charges WHERE institution=%s AND admission=%s AND settled_at IS NULL",(i,admission)).fetchall()
        return {'cleared':not loans and not charges,'loans':loans,'charges':charges}
    @app.post('/api/library/charges')
    def charge(b:Charge,req:Request):
        a=auth(req,True)
        with db() as c:
            r=c.execute("INSERT INTO department_portal.library_charges(institution,admission,accession,loan_key,reason,amount) SELECT institution,admission,accession,id,%s,%s FROM department_portal.library_loans WHERE institution=%s AND id=%s ON CONFLICT(institution,loan_key) DO NOTHING RETURNING id",(b.reason,b.amount,a['institution'],b.loan_id)).fetchone()
            if not r:raise HTTPException(409,'Loan unavailable')
            audit(c,a,'library_charge_created')
        return r
    @app.get('/api/library/charges')
    def charges(req:Request):
        a=session(req)
        if a['department'] not in {'Library','Finance'}:raise HTTPException(403,'Access denied')
        with db() as c:return c.execute("SELECT * FROM department_portal.library_charges WHERE institution=%s ORDER BY id DESC LIMIT 500",(a['institution'],)).fetchall()
    @app.post('/api/library/charges/{id}/settle')
    def settle(id:int,b:Settlement,req:Request):
        a=session(req)
        if a['department']!='Finance' or a['role'] not in {'Bursar','Accountant','Finance Officer'}:raise HTTPException(403,'Accounts permission required')
        with db() as c:
            r=c.execute("UPDATE department_portal.library_charges SET settled_at=now(),payment_reference=%s WHERE institution=%s AND id=%s AND settled_at IS NULL RETURNING id",(b.reference,a['institution'],id)).fetchone()
            if not r:raise HTTPException(409,'Open charge required')
            audit(c,a,'library_charge_settled')
        return r
    @app.post('/api/library/requests')
    def request_books(b:Purchase,req:Request):
        a=auth(req,True)
        with db() as c:
            r=c.execute("INSERT INTO department_portal.library_requests(institution,title,quantity,created_by) VALUES(%s,%s,%s,%s) RETURNING id",(a['institution'],b.title,b.quantity,a['id'])).fetchone();audit(c,a,'library_purchase_requested')
        return r
    @app.get('/api/library/requests')
    def requests(req:Request):
        a=session(req)
        if a['department'] not in {'Library','Procurement','Finance','Stores'}:raise HTTPException(403,'Access denied')
        with db() as c:return c.execute("SELECT * FROM department_portal.library_requests WHERE institution=%s ORDER BY id DESC LIMIT 500",(a['institution'],)).fetchall()
from decimal import Decimal
from typing import Literal
class Charge(BaseModel):
    loan_id:int
    reason:Literal['lost','damaged','overdue']
    amount:Decimal=Field(gt=0,max_digits=14,decimal_places=2)
class Settlement(BaseModel):
    reference:str=Field(min_length=3,max_length=100)
class Purchase(BaseModel):
    title:str=Field(min_length=1,max_length=300)
    quantity:int=Field(gt=0,le=10000)
DDL+="""CREATE TABLE IF NOT EXISTS department_portal.library_charges(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,admission text NOT NULL,accession text NOT NULL,loan_key bigint NOT NULL,reason text NOT NULL,amount numeric(14,2) NOT NULL,settled_at timestamptz,payment_reference text,UNIQUE(institution,loan_key));
CREATE TABLE IF NOT EXISTS department_portal.library_requests(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,title text NOT NULL,quantity integer NOT NULL,created_by bigint NOT NULL,created_at timestamptz DEFAULT now());"""

class Resource(BaseModel):
    title:str=Field(min_length=1,max_length=300)
    url:str=Field(pattern=r'^https://[^\s]+$',max_length=2000)
    subject:str=Field(max_length=100)
class Reservation(BaseModel):
    accession:str
    admission:str
class Stocktake(BaseModel):
    accession:str
    condition:Literal['good','damaged','missing']
class Allocation(BaseModel):
    accession:str
    class_name:str=Field(min_length=1,max_length=80)
    subject:str=Field(min_length=1,max_length=100)
    curriculum:Literal['CBC','CBE','8-4-4']
DDL+="""CREATE TABLE IF NOT EXISTS department_portal.library_resources(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,title text NOT NULL,url text NOT NULL,subject text NOT NULL);
CREATE TABLE IF NOT EXISTS department_portal.library_reservations(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,accession text NOT NULL,admission text NOT NULL,created_at timestamptz DEFAULT now(),closed_at timestamptz,FOREIGN KEY(institution,accession) REFERENCES department_portal.library_books(institution,accession),FOREIGN KEY(institution,admission) REFERENCES department_portal.meal_learners(institution,admission));
CREATE UNIQUE INDEX IF NOT EXISTS library_reservation_open ON department_portal.library_reservations(institution,accession,admission) WHERE closed_at IS NULL;
CREATE TABLE IF NOT EXISTS department_portal.library_stocktake(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,accession text NOT NULL,condition text NOT NULL,checked_by bigint NOT NULL,checked_at timestamptz DEFAULT now(),FOREIGN KEY(institution,accession) REFERENCES department_portal.library_books(institution,accession));
CREATE TABLE IF NOT EXISTS department_portal.library_allocations(institution text,accession text,class_name text NOT NULL,subject text NOT NULL,curriculum text NOT NULL,PRIMARY KEY(institution,accession),FOREIGN KEY(institution,accession) REFERENCES department_portal.library_books(institution,accession));"""
def install_extended(app,db,session):
    def access(req):
        a=session(req)
        if a['department']!='Library' or a['role'] not in {'Librarian','Library Manager','Library Assistant'}:raise HTTPException(403,'Library permission required')
        return a
    def write(c,a,action):
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,'Library')",(a['id'],action))
    @app.post('/api/library/resources')
    def resource(b:Resource,req:Request):
        a=access(req)
        with db() as c:
            r=c.execute("INSERT INTO department_portal.library_resources(institution,title,url,subject) VALUES(%s,%s,%s,%s) RETURNING id",(a['institution'],b.title,b.url,b.subject)).fetchone();write(c,a,'library_resource_added')
        return r
    @app.post('/api/library/reservations')
    def reserve(b:Reservation,req:Request):
        a=access(req)
        with db() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(a['institution']+':library:'+b.accession,))
            r=c.execute("INSERT INTO department_portal.library_reservations(institution,accession,admission) SELECT %s,%s,%s WHERE EXISTS(SELECT 1 FROM department_portal.library_books WHERE institution=%s AND accession=%s) AND EXISTS(SELECT 1 FROM department_portal.meal_learners WHERE institution=%s AND admission=%s AND active) ON CONFLICT DO NOTHING RETURNING id",(a['institution'],b.accession,b.admission,a['institution'],b.accession,a['institution'],b.admission)).fetchone()
            if not r:raise HTTPException(409,'Invalid or duplicate reservation')
            write(c,a,'library_reserved')
        return r
    @app.post('/api/library/reservations/{id}/close')
    def close(id:int,req:Request):
        a=access(req)
        with db() as c:
            r=c.execute("UPDATE department_portal.library_reservations SET closed_at=now() WHERE institution=%s AND id=%s AND closed_at IS NULL RETURNING id",(a['institution'],id)).fetchone()
            if not r:raise HTTPException(404,'Open reservation not found')
            write(c,a,'library_reservation_closed')
        return r
    @app.post('/api/library/stocktake')
    def stock(b:Stocktake,req:Request):
        a=access(req)
        with db() as c:
            r=c.execute("INSERT INTO department_portal.library_stocktake(institution,accession,condition,checked_by) SELECT institution,accession,%s,%s FROM department_portal.library_books WHERE institution=%s AND accession=%s RETURNING id",(b.condition,a['id'],a['institution'],b.accession)).fetchone()
            if not r:raise HTTPException(404,'Book not found')
            write(c,a,'library_stock_checked')
        return r
    @app.post('/api/library/allocations')
    def allocate(b:Allocation,req:Request):
        a=access(req)
        with db() as c:
            r=c.execute("INSERT INTO department_portal.library_allocations SELECT institution,accession,%s,%s,%s FROM department_portal.library_books WHERE institution=%s AND accession=%s ON CONFLICT(institution,accession) DO UPDATE SET class_name=excluded.class_name,subject=excluded.subject,curriculum=excluded.curriculum RETURNING accession",(b.class_name,b.subject,b.curriculum,a['institution'],b.accession)).fetchone()
            if not r:raise HTTPException(404,'Book not found')
            write(c,a,'library_textbook_allocated')
        return r
    @app.get('/api/library/extended/{kind}')
    def listing(kind:Literal['resources','reservations','stocktake','allocations'],req:Request):
        a=access(req)
        from psycopg import sql
        with db() as c:return c.execute(sql.SQL("SELECT * FROM department_portal.{} WHERE institution=%s LIMIT 1000").format(sql.Identifier('library_'+kind)),(a['institution'],)).fetchall()
