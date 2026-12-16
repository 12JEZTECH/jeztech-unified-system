from datetime import date
from typing import Literal
from fastapi import Request,HTTPException
from pydantic import BaseModel,Field
DDL="""CREATE TABLE IF NOT EXISTS department_portal.learner_clearance(institution text,admission text,department text,approved_by bigint NOT NULL,approved_at timestamptz DEFAULT now(),PRIMARY KEY(institution,admission,department));
CREATE TABLE IF NOT EXISTS department_portal.learner_profiles(institution text,admission text,full_name text NOT NULL,class_name text NOT NULL,admitted_on date NOT NULL,status text NOT NULL DEFAULT 'active',exit_date date,PRIMARY KEY(institution,admission),FOREIGN KEY(institution,admission) REFERENCES department_portal.meal_learners(institution,admission));"""
class Learner(BaseModel):
    admission:str=Field(min_length=1,max_length=80)
    full_name:str=Field(min_length=1,max_length=200)
    class_name:str=Field(min_length=1,max_length=80)
    admitted_on:date
class Batch(BaseModel):
    learners:list[Learner]=Field(min_length=1,max_length=1000)
class Exit(BaseModel):
    status:Literal['graduated','transferred','withdrawn']
    exit_date:date
def install(app,db,session):
    def admin(req,exit=False):
        a=session(req)
        if a['department']!='Administration' or a['role'] not in ({'School Administrator','Principal','Deputy Principal'} if exit else {'School Administrator','Principal','Deputy Principal','Secretary'}):raise HTTPException(403,'Admissions permission required')
        return a
    def audit(c,a,action):
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,'Administration')",(a['id'],action))
    @app.post('/api/admissions/batch')
    def batch(b:Batch,req:Request):
        a=admin(req);i=a['institution'];added=0;skipped=[]
        with db() as c:
            for l in b.learners:
                n=l.admission.strip()
                if not n or not l.full_name.strip() or not l.class_name.strip():raise HTTPException(422,'Blank learner field')
                c.execute("INSERT INTO department_portal.meal_learners(institution,admission) VALUES(%s,%s) ON CONFLICT DO NOTHING",(i,n))
                r=c.execute("INSERT INTO department_portal.learner_profiles(institution,admission,full_name,class_name,admitted_on) VALUES(%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING admission",(i,n,l.full_name.strip(),l.class_name.strip(),l.admitted_on)).fetchone()
                if r:added+=1
                else:skipped.append(n)
            audit(c,a,'admissions_batch')
        return {'added':added,'duplicates_skipped':skipped}
    @app.get('/api/admissions/learners')
    def learners(req:Request,status:Literal['active','graduated','transferred','withdrawn']='active',offset:int=0):
        a=admin(req)
        with db() as c:return c.execute("SELECT admission,full_name,class_name,admitted_on,status,exit_date FROM department_portal.learner_profiles WHERE institution=%s AND status=%s ORDER BY full_name,admission LIMIT 100 OFFSET %s",(a['institution'],status,max(0,offset))).fetchall()
    @app.post('/api/admissions/{admission}/exit')
    def exit_learner(admission:str,b:Exit,req:Request):
        a=admin(req,True);i=a['institution']
        with db() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(i+':learner:'+admission,))
            if c.execute("SELECT 1 FROM department_portal.library_loans WHERE institution=%s AND admission=%s AND returned_at IS NULL",(i,admission)).fetchone():raise HTTPException(409,'Library clearance required: outstanding books')
            if c.execute("SELECT 1 FROM department_portal.library_charges WHERE institution=%s AND admission=%s AND settled_at IS NULL",(i,admission)).fetchone():raise HTTPException(409,'Accounts clearance required: outstanding library charges')
            approved={r['department'] for r in c.execute("SELECT department FROM department_portal.learner_clearance WHERE institution=%s AND admission=%s",(i,admission)).fetchall()}
            if not {'Finance','Exam Analytics','Stores','Kitchen','Administration'}.issubset(approved):raise HTTPException(409,'Departmental clearance incomplete')
            r=c.execute("UPDATE department_portal.learner_profiles SET status=%s,exit_date=%s WHERE institution=%s AND admission=%s AND status='active' AND admitted_on<=%s AND %s<=CURRENT_DATE RETURNING admission",(b.status,b.exit_date,i,admission,b.exit_date,b.exit_date)).fetchone()
            if not r:raise HTTPException(409,'Active learner and valid exit date required')
            c.execute("UPDATE department_portal.meal_learners SET active=false WHERE institution=%s AND admission=%s",(i,admission))
            audit(c,a,'learner_'+b.status)
        return r
    @app.get('/api/smart-search')
    def search(req:Request,q:str):
        a=session(req);i=a['institution'];q=q.strip()
        if len(q)<2 or len(q)>100:raise HTTPException(422,'Enter 2 to 100 characters')
        terms=[t for t in q.split() if t.lower() not in {'find','show','me','search','for','learner','student','book','item'}] or [q]
        pattern='%'+ '%'.join(t.replace('%','').replace('_','') for t in terms)+'%'
        result={}
        with db() as c:
            if a['department'] in {'Administration','Exam Analytics','Finance','Library'}:
                result['learners']=c.execute("SELECT admission,full_name,class_name,status FROM department_portal.learner_profiles WHERE institution=%s AND (full_name||' '||admission||' '||class_name) ILIKE %s ORDER BY full_name LIMIT 30",(i,pattern)).fetchall()
            if a['department']=='Library':
                result['books']=c.execute("SELECT accession,title,author FROM department_portal.library_books WHERE institution=%s AND (title||' '||author||' '||accession) ILIKE %s LIMIT 30",(i,pattern)).fetchall()
            result['department_records']=c.execute("SELECT id,title FROM department_portal.records WHERE institution=%s AND department=%s AND title ILIKE %s LIMIT 30",(i,a['department'],pattern)).fetchall()
        return result

    @app.post('/api/admissions/excel')
    def excel(b:ExcelUpload,req:Request):
        admin(req)
        import base64,io,zipfile
        from openpyxl import load_workbook
        try:
            raw=base64.b64decode(b.data,validate=True)
            if len(raw)>2000000:raise ValueError()
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                if sum(x.file_size for x in z.infolist())>20000000:raise ValueError()
            w=load_workbook(io.BytesIO(raw),read_only=True,data_only=True)
            rows=w.active.iter_rows(values_only=True)
            if tuple(next(rows))!=('admission','full_name','class_name','admitted_on'):raise ValueError()
            items=[]
            for r in rows:
                if not any(v is not None for v in r):continue
                if len(items)>=1000:raise ValueError()
                d=r[3]
                if hasattr(d,'date'):d=d.date()
                items.append(Learner(admission=str(r[0] or ''),full_name=str(r[1] or ''),class_name=str(r[2] or ''),admitted_on=d))
            w.close()
            payload=Batch(learners=items)
        except Exception:raise HTTPException(422,'Invalid Excel file; use the admission template, maximum 1000 rows')
        return batch(payload,req)
class ExcelUpload(BaseModel):
    data:str=Field(max_length=2700000)

def install_clearance(app,db,session):
    required={'Finance','Exam Analytics','Stores','Kitchen','Administration'}
    roles={'Finance':{'Bursar','Accountant','Finance Officer'},'Exam Analytics':{'Director of Studies','Examination Officer'},'Stores':{'Stores Manager','Storekeeper'},'Kitchen':{'Catering Manager','Head Cook'},'Administration':{'Principal','Deputy Principal','School Administrator'}}
    @app.get('/api/clearance/{admission}')
    def status(admission:str,req:Request):
        a=session(req);i=a['institution']
        if a['department'] not in required|{'Library'}:raise HTTPException(403,'Clearance access required')
        with db() as c:
            learner=c.execute("SELECT admission,full_name,class_name,status FROM department_portal.learner_profiles WHERE institution=%s AND admission=%s",(i,admission)).fetchone()
            if not learner:raise HTTPException(404,'Learner not found')
            approvals=c.execute("SELECT department,approved_at FROM department_portal.learner_clearance WHERE institution=%s AND admission=%s",(i,admission)).fetchall()
            library=not c.execute("SELECT 1 FROM department_portal.library_loans WHERE institution=%s AND admission=%s AND returned_at IS NULL UNION ALL SELECT 1 FROM department_portal.library_charges WHERE institution=%s AND admission=%s AND settled_at IS NULL",(i,admission,i,admission)).fetchone()
            school=c.execute("SELECT name FROM department_portal.institutions WHERE code=%s",(i,)).fetchone()
        checks={d:any(r['department']==d for r in approvals) for d in sorted(required)}
        checks['Library']=library
        return {'institution':school['name'] if school else i,'learner':learner,'checks':checks,'cleared':all(checks.values()),'approvals':approvals}
    @app.post('/api/clearance/{admission}/decision')
    def decision(admission:str,b:ClearanceDecision,req:Request):
        a=session(req);i=a['institution'];d=a['department']
        if a['role'] not in roles.get(d,set()):raise HTTPException(403,'Department approval permission required')
        with db() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(i+':learner:'+admission,))
            if not c.execute("SELECT 1 FROM department_portal.learner_profiles WHERE institution=%s AND admission=%s AND status='active'",(i,admission)).fetchone():raise HTTPException(409,'Active learner required')
            if b.approve:
                c.execute("INSERT INTO department_portal.learner_clearance(institution,admission,department,approved_by) VALUES(%s,%s,%s,%s) ON CONFLICT(institution,admission,department) DO UPDATE SET approved_by=excluded.approved_by,approved_at=now()",(i,admission,d,a['id']))
            else:c.execute("DELETE FROM department_portal.learner_clearance WHERE institution=%s AND admission=%s AND department=%s",(i,admission,d))
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,%s)",(a['id'],'clearance_approved' if b.approve else 'clearance_revoked',d))
        return {'ok':True}
class ClearanceDecision(BaseModel):
    approve:bool
