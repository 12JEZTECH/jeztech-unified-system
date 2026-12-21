import os, secrets, hashlib
import finance
import kitchen
import tenants
import library
import admissions
import learning_portal
from pathlib import Path
from contextlib import asynccontextmanager
import psycopg
from psycopg.rows import dict_row
from argon2 import PasswordHasher
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
ph=PasswordHasher()
def db():
    return psycopg.connect(os.environ["DATABASE_URL"],row_factory=dict_row)
@asynccontextmanager
async def lifespan(app):
    with db() as c:
        c.execute("CREATE SCHEMA IF NOT EXISTS department_portal")
        c.execute("""CREATE TABLE IF NOT EXISTS department_portal.accounts(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, institution text NOT NULL, identity text NOT NULL, password_hash text NOT NULL, active boolean DEFAULT true, UNIQUE(institution,identity));
        CREATE TABLE IF NOT EXISTS department_portal.roles(account_id bigint REFERENCES department_portal.accounts(id), department text NOT NULL, role text NOT NULL, PRIMARY KEY(account_id,department,role));
        CREATE TABLE IF NOT EXISTS department_portal.sessions(token_hash text PRIMARY KEY, account_id bigint REFERENCES department_portal.accounts(id), department text NOT NULL, role text NOT NULL, expires timestamptz NOT NULL);
        CREATE TABLE IF NOT EXISTS department_portal.records(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL, department text NOT NULL, title text NOT NULL, amount numeric(14,2), created_by bigint REFERENCES department_portal.accounts(id), created_at timestamptz DEFAULT now());
        CREATE TABLE IF NOT EXISTS department_portal.attempts(institution text, identity text, attempted_at timestamptz DEFAULT now());
        CREATE TABLE IF NOT EXISTS department_portal.audit(account_id bigint, action text, department text, created_at timestamptz DEFAULT now());""")
        c.execute(finance.DDL)
        c.execute(kitchen.DDL)
        c.execute(tenants.DDL)
        c.execute(library.DDL)
        c.execute(admissions.DDL)
        c.execute(learning_portal.DDL)
        bootstrap=os.environ.get('PORTAL_BOOTSTRAP_PASSWORD')
        if bootstrap:
            c.execute("SELECT pg_advisory_xact_lock(hashtext('portal-superadmin-bootstrap'))")
            a=c.execute("INSERT INTO department_portal.accounts(institution,identity,password_hash,active) VALUES('jeztech','jeztechenterprises@gmail.com',%s,true) ON CONFLICT(institution,identity) DO NOTHING RETURNING id",(ph.hash(bootstrap),)).fetchone()
            if a:
                c.execute("INSERT INTO department_portal.roles VALUES(%s,'Administration','Super Administrator')",(a['id'],))
                print('Super administrator provisioned',flush=True)
            else:
                print('Bootstrap skipped: account already exists',flush=True)
    yield
app=FastAPI(lifespan=lifespan)
@app.get("/")
def home(): return FileResponse(Path(__file__).with_name("index.html"))
@app.get("/health")
def health():
    with db() as c: c.execute("SELECT 1")
    return {"ok":True}
class Login(BaseModel):
    institution:str=Field(min_length=1,max_length=100)
    identity:str=Field(min_length=1,max_length=254)
    password:str=Field(min_length=1,max_length=256)
    department:str=Field(max_length=80)
    role:str=Field(max_length=80)
@app.post("/api/login")
def login(body:Login,response:Response):
    inst=body.institution.strip().lower(); ident=body.identity.strip().lower()
    with db() as c:
        c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(inst+":"+ident,))
        n=c.execute("SELECT count(*) AS n FROM department_portal.attempts WHERE institution=%s AND identity=%s AND attempted_at>now()-interval '15 minutes'",(inst,ident)).fetchone()["n"]
        if n>=8: raise HTTPException(429,"Try again later")
        c.execute("INSERT INTO department_portal.attempts(institution,identity) VALUES(%s,%s)",(inst,ident))
        a=c.execute("SELECT * FROM department_portal.accounts WHERE institution=%s AND identity=%s AND active",(inst,ident)).fetchone()
        valid=False
        if a:
            try: valid=ph.verify(a["password_hash"],body.password)
            except Exception: pass
        if not valid or not c.execute("SELECT 1 FROM department_portal.roles WHERE account_id=%s AND department=%s AND role=%s",(a["id"],body.department,body.role)).fetchone():
            c.commit()
            raise HTTPException(401,"Invalid credentials or assigned role")
        t=c.execute("SELECT status,expires_at>now() AS current FROM department_portal.institutions WHERE code=%s",(inst,)).fetchone()
        if t and (t['status']!='active' or not t['current']): raise HTTPException(403,'Institution approval or subscription required')
        c.execute("DELETE FROM department_portal.attempts WHERE institution=%s AND identity=%s",(inst,ident))
        token=secrets.token_urlsafe(32)
        c.execute("INSERT INTO department_portal.sessions VALUES(%s,%s,%s,%s,now()+interval '8 hours')",(hashlib.sha256(token.encode()).hexdigest(),a["id"],body.department,body.role))
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,'login',%s)",(a["id"],body.department))
    response.set_cookie("portal_session",token,httponly=True,secure=True,samesite="strict",max_age=28800)
    return {"department":body.department,"role":body.role}
def session(req):
    token=req.cookies.get("portal_session","")
    with db() as c:
        a=c.execute("""SELECT a.id,a.institution,s.department,s.role FROM department_portal.sessions s JOIN department_portal.accounts a ON a.id=s.account_id JOIN department_portal.roles r ON r.account_id=a.id AND r.department=s.department AND r.role=s.role WHERE s.token_hash=%s AND s.expires>now() AND a.active""",(hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        if a:
            t=c.execute("SELECT status,expires_at>now() AS current FROM department_portal.institutions WHERE code=%s",(a['institution'],)).fetchone()
            if t and (t['status']!='active' or not t['current']): raise HTTPException(403,'Institution subscription inactive')
    if not a: raise HTTPException(401,"Sign in required")
    return a
@app.get("/api/me")
def me(req:Request): return session(req)
@app.post("/api/logout")
def logout(req:Request,response:Response):
    with db() as c: c.execute("DELETE FROM department_portal.sessions WHERE token_hash=%s",(hashlib.sha256(req.cookies.get("portal_session","").encode()).hexdigest(),))
    response.delete_cookie("portal_session",secure=True,httponly=True,samesite="strict")
    return {"ok":True}
@app.get("/api/records")
def records(req:Request):
    a=session(req)
    with db() as c: return c.execute("SELECT id,title,amount,created_at FROM department_portal.records WHERE institution=%s AND department=%s ORDER BY id DESC LIMIT 100",(a["institution"],a["department"])).fetchall()

@app.get("/workspace")
def workspace(req:Request):
    a=session(req)
    if a["department"]=="Administration" and a["role"] in {"Super Administrator","School Administrator"}: return FileResponse(Path(__file__).with_name("institution-management.html"),headers={"Cache-Control":"no-store"})
    if a["department"]=="Learning": return FileResponse(Path(__file__).with_name("learning-portal.html"),headers={"Cache-Control":"no-store"})
    if a["department"]=="Library": return FileResponse(Path(__file__).with_name("library.html"))
    return FileResponse(Path(__file__).with_name("workspace.html"))
from decimal import Decimal
class Record(BaseModel):
    title:str=Field(min_length=1,max_length=300)
    amount:Decimal=Field(ge=0,max_digits=14,decimal_places=2)
@app.post("/api/records")
def create_record(body:Record,req:Request):
    a=session(req)
    allowed={"Finance":{"Bursar","Accountant","Cashier","Finance Officer"},"Procurement":{"Procurement Officer"},"Stores":{"Storekeeper","Inventory Officer","Stores Manager"},"Kitchen":{"Catering Manager","Head Cook","Food Consumption Officer"}}
    if a["role"] not in allowed.get(a["department"],set()): raise HTTPException(403,"Write permission required")
    with db() as c:
        r=c.execute("INSERT INTO department_portal.records(institution,department,title,amount,created_by) VALUES(%s,%s,%s,%s,%s) RETURNING id",(a["institution"],a["department"],body.title,body.amount,a["id"])).fetchone()
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,'record_created',%s)",(a["id"],a["department"]))
    return r

finance.install(app,db,session)

@app.get("/finance")
def finance_page(req:Request):
    a=session(req)
    if a["department"]!="Finance": raise HTTPException(403,"Finance access required")
    return FileResponse(Path(__file__).with_name("finance.html"))

kitchen.install(app,db,session)
@app.get('/meal-management')
def meal_management(req:Request):
    a=session(req)
    if a['department'] not in {'Kitchen','Finance','Administration','Stores'}: raise HTTPException(403,'Department access required')
    return FileResponse(Path(__file__).with_name('meal-management.html'))

tenants.install(app,db,session,ph)
@app.get('/register')
def registration_page(): return FileResponse(Path(__file__).with_name('registration.html'))
@app.get('/institution-management')
def institution_page(req:Request):
    a=session(req)
    if a['department']!='Administration' or a['role'] not in {'School Administrator','Super Administrator'}:raise HTTPException(403,'Administrator required')
    return FileResponse(Path(__file__).with_name('institution-management.html'))

library.install(app,db,session)

library.install_extended(app,db,session)

@app.get('/print-centre')
def print_centre(req:Request):
    a=session(req)
    if a['department'] not in {'Finance','Exam Analytics','Administration'}:raise HTTPException(403,'Print access required')
    return FileResponse(Path(__file__).with_name('printing.html'),headers={'Cache-Control':'no-store'})

admissions.install(app,db,session)
@app.get('/learner-centre')
def learner_centre(req:Request):
    session(req)
    return FileResponse(Path(__file__).with_name('admissions.html'),headers={'Cache-Control':'no-store'})

admissions.install_clearance(app,db,session)
@app.get('/clearance')
def clearance_page(req:Request):
    a=session(req)
    if a['department'] not in {'Finance','Exam Analytics','Stores','Kitchen','Administration','Library'}:raise HTTPException(403,'Clearance access required')
    return FileResponse(Path(__file__).with_name('clearance.html'),headers={'Cache-Control':'no-store'})

learning_portal.install(app,db,session,ph)
@app.get('/learning-portal')
def learning_page(req:Request):
    a=session(req)
    if a['department'] not in {'Learning','Administration','Exam Analytics','Library'}:raise HTTPException(403,'Permission required')
    return FileResponse(Path(__file__).with_name('learning-portal.html'),headers={'Cache-Control':'no-store'})

learning_portal.install_more(app,db,session)

finance.install_fees(app,db,session)
