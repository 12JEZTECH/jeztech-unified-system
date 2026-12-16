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
            r=c.execute("INSERT INTO department_portal.library_loans(institution,accession,admission,due_date,issued_by) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(institution,accession) WHERE returned_at IS NULL DO NOTHING RETURNING id",(i,b.accession,b.admission,b.due_date,a['id'])).fetchone()
            if not r:raise HTTPException(409,'Book already issued')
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
