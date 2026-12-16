import secrets, os, hmac
from datetime import datetime, timezone, timedelta
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
DDL="""CREATE TABLE IF NOT EXISTS department_portal.institutions(code text PRIMARY KEY,name text NOT NULL,email text NOT NULL,phone text NOT NULL,status text NOT NULL DEFAULT 'pending',expires_at timestamptz,created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS department_portal.subscription_events(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text REFERENCES department_portal.institutions(code),reference text UNIQUE NOT NULL,amount numeric(14,2) NOT NULL CHECK(amount>=0),days integer NOT NULL CHECK(days>0),created_at timestamptz DEFAULT now());"""
class Registration(BaseModel):
    name:str=Field(min_length=2,max_length=200)
    email:str=Field(min_length=5,max_length=254,pattern=r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
    phone:str=Field(min_length=7,max_length=30)
    password:str=Field(min_length=12,max_length=128)
class Approval(BaseModel):
    days:int=Field(default=30,ge=1,le=366)
class Renewal(BaseModel):
    days:int=Field(ge=1,le=366)
    amount:float=Field(ge=0,le=100000000)
    reference:str=Field(min_length=3,max_length=100)
class Staff(BaseModel):
    identity:str=Field(min_length=3,max_length=254)
    password:str=Field(min_length=12,max_length=128)
    department:str
    role:str
ROLES={'Library':{'Librarian','Library Assistant','Library Manager'},'Finance':{'Finance Officer','Bursar','Accountant','Cashier','Auditor'},'Exam Analytics':{'Director of Studies','Examination Officer','Head of Department','Teacher','Class Teacher'},'Procurement':{'Procurement Officer','Tender Committee','Approving Officer'},'Stores':{'Storekeeper','Inventory Officer','Stores Manager'},'Kitchen':{'Catering Manager','Head Cook','Kitchen Staff','Food Consumption Officer'},'Administration':{'School Administrator','Principal','Deputy Principal','Secretary'}}
def install(app,db,session,ph):
    def superadmin(req):
        a=session(req)
        if a['department']!='Administration' or a['role']!='Super Administrator':raise HTTPException(403,'Super administrator required')
        return a
    @app.post('/api/institutions/register')
    def register(b:Registration):
        code='inst-'+secrets.token_hex(6)
        with db() as c:
            c.execute("INSERT INTO department_portal.institutions(code,name,email,phone) VALUES(%s,%s,%s,%s)",(code,b.name,b.email.lower(),b.phone))
            a=c.execute("INSERT INTO department_portal.accounts(institution,identity,password_hash,active) VALUES(%s,%s,%s,false) RETURNING id",(code,b.email.lower(),ph.hash(b.password))).fetchone()
            c.execute("INSERT INTO department_portal.roles VALUES(%s,'Administration','School Administrator')",(a['id'],))
        return {'institution':code,'status':'pending'}
    @app.get('/api/superadmin/institutions')
    def institutions(req:Request):
        superadmin(req)
        with db() as c:return c.execute("SELECT * FROM department_portal.institutions ORDER BY created_at DESC LIMIT 500").fetchall()
    @app.post('/api/superadmin/institutions/{code}/approve')
    def approve(code:str,b:Approval,req:Request):
        a=superadmin(req)
        with db() as c:
            r=c.execute("UPDATE department_portal.institutions SET status='active',expires_at=now()+%s*interval '1 day' WHERE code=%s AND status='pending' RETURNING code",(b.days,code)).fetchone()
            if not r:raise HTTPException(409,'Pending institution required')
            c.execute("UPDATE department_portal.accounts SET active=true WHERE institution=%s",(code,))
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,'Administration')",(a['id'],'institution_approved:'+code))
        return r
    @app.post('/api/superadmin/institutions/{code}/renew')
    def renew(code:str,b:Renewal,req:Request):
        a=superadmin(req)
        with db() as c:
            r=c.execute("UPDATE department_portal.institutions SET expires_at=greatest(now(),expires_at)+%s*interval '1 day',status='active' WHERE code=%s AND status='active' RETURNING code,expires_at",(b.days,code)).fetchone()
            if not r:raise HTTPException(409,'Approved institution required')
            c.execute("INSERT INTO department_portal.subscription_events(institution,reference,amount,days) VALUES(%s,%s,%s,%s)",(code,b.reference,b.amount,b.days))
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,'Administration')",(a['id'],'subscription_renewed:'+code))
        return r
    @app.post('/api/superadmin/institutions/{code}/suspend')
    def suspend(code:str,req:Request):
        a=superadmin(req)
        with db() as c:
            c.execute("UPDATE department_portal.institutions SET status='suspended' WHERE code=%s AND status='active'",(code,))
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,'Administration')",(a['id'],'institution_suspended:'+code))
        return {'ok':True}
    @app.post('/api/institution/staff')
    def staff(b:Staff,req:Request):
        a=session(req)
        if a['department']!='Administration' or a['role']!='School Administrator':raise HTTPException(403,'Institution administrator required')
        if b.role not in ROLES.get(b.department,set()) or b.role=='School Administrator':raise HTTPException(422,'Invalid staff role')
        with db() as c:
            r=c.execute("INSERT INTO department_portal.accounts(institution,identity,password_hash) VALUES(%s,%s,%s) RETURNING id",(a['institution'],b.identity.strip().lower(),ph.hash(b.password))).fetchone()
            c.execute("INSERT INTO department_portal.roles VALUES(%s,%s,%s)",(r['id'],b.department,b.role))
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,'staff_created','Administration')",(a['id'],))
        return r
