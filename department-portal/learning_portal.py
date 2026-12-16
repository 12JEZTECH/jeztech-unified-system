from datetime import date
from fastapi import Request,HTTPException
from pydantic import BaseModel,Field
from typing import Literal
DDL="""CREATE TABLE IF NOT EXISTS department_portal.learner_access(account_id bigint NOT NULL,institution text NOT NULL,admission text NOT NULL,PRIMARY KEY(account_id,institution,admission),FOREIGN KEY(institution,admission) REFERENCES department_portal.learner_profiles(institution,admission));
CREATE TABLE IF NOT EXISTS department_portal.published_results(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,admission text NOT NULL,exam text NOT NULL,subject text NOT NULL,score numeric NOT NULL,maximum numeric NOT NULL,UNIQUE(institution,admission,exam,subject),FOREIGN KEY(institution,admission) REFERENCES department_portal.learner_profiles(institution,admission));
CREATE TABLE IF NOT EXISTS department_portal.assignments(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,class_name text NOT NULL,subject text NOT NULL,title text NOT NULL,instructions text NOT NULL,due_date date NOT NULL,created_by bigint NOT NULL);
CREATE TABLE IF NOT EXISTS department_portal.library_default_rates(institution text PRIMARY KEY,daily_rate numeric(12,2) NOT NULL CHECK(daily_rate>=0),maximum numeric(12,2) NOT NULL CHECK(maximum>=0));"""
class Access(BaseModel):
    identity:str=Field(min_length=3,max_length=254)
    password:str=Field(min_length=12,max_length=128)
    admission:str
    role:Literal['Student','Parent']
class Result(BaseModel):
    admission:str
    exam:str=Field(min_length=1,max_length=100)
    subject:str=Field(min_length=1,max_length=100)
    score:float=Field(ge=0,le=10000)
    maximum:float=Field(gt=0,le=10000)
class Assignment(BaseModel):
    class_name:str
    subject:str
    title:str=Field(min_length=1,max_length=200)
    instructions:str=Field(min_length=1,max_length=10000)
    due_date:date
class Rate(BaseModel):
    daily_rate:float=Field(ge=0,le=100000)
    maximum:float=Field(ge=0,le=1000000)
def install(app,db,session,ph):
    def authorize(req,department,roles):
        a=session(req)
        if a['department']!=department or a['role'] not in roles:raise HTTPException(403,'Permission required')
        return a
    def audit(c,a,action):
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,%s)",(a['id'],action,a['department']))
    @app.post('/api/learning/access')
    def access(b:Access,req:Request):
        a=authorize(req,'Administration',{'School Administrator','Principal'});i=a['institution']
        with db() as c:
            if not c.execute("SELECT 1 FROM department_portal.learner_profiles WHERE institution=%s AND admission=%s",(i,b.admission)).fetchone():raise HTTPException(404,'Learner not found')
            identity=b.identity.strip().lower()
            if len(identity)<3:raise HTTPException(422,'Invalid username')
            r=c.execute("INSERT INTO department_portal.accounts(institution,identity,password_hash) VALUES(%s,%s,%s) ON CONFLICT DO NOTHING RETURNING id",(i,identity,ph.hash(b.password))).fetchone()
            if not r:raise HTTPException(409,'Username exists; use a separate account')
            c.execute("INSERT INTO department_portal.roles VALUES(%s,'Learning',%s)",(r['id'],b.role))
            c.execute("INSERT INTO department_portal.learner_access VALUES(%s,%s,%s)",(r['id'],i,b.admission));audit(c,a,'learner_access_created')
        return {'ok':True}
    @app.post('/api/learning/results')
    def result(b:Result,req:Request):
        a=authorize(req,'Exam Analytics',{'Director of Studies','Examination Officer'})
        if b.score>b.maximum:raise HTTPException(422,'Score exceeds maximum')
        with db() as c:
            if not c.execute("SELECT 1 FROM department_portal.learner_profiles WHERE institution=%s AND admission=%s",(a['institution'],b.admission)).fetchone():raise HTTPException(404,'Learner not found')
            c.execute("INSERT INTO department_portal.published_results(institution,admission,exam,subject,score,maximum) VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(institution,admission,exam,subject) DO UPDATE SET score=excluded.score,maximum=excluded.maximum",(a['institution'],b.admission,b.exam,b.subject,b.score,b.maximum));audit(c,a,'result_published')
        return {'ok':True}
    @app.post('/api/learning/assignments')
    def assignment(b:Assignment,req:Request):
        a=authorize(req,'Exam Analytics',{'Director of Studies','Examination Officer','Teacher','Class Teacher','Head of Department'})
        with db() as c:
            c.execute("INSERT INTO department_portal.assignments(institution,class_name,subject,title,instructions,due_date,created_by) VALUES(%s,%s,%s,%s,%s,%s,%s)",(a['institution'],b.class_name,b.subject,b.title,b.instructions,b.due_date,a['id']));audit(c,a,'assignment_published')
        return {'ok':True}
    @app.get('/api/learning/dashboard')
    def dashboard(req:Request):
        a=authorize(req,'Learning',{'Student','Parent'})
        with db() as c:
            learners=c.execute("SELECT p.admission,p.full_name,p.class_name,p.status FROM department_portal.learner_profiles p JOIN department_portal.learner_access l USING(institution,admission) WHERE l.account_id=%s AND p.institution=%s",(a['id'],a['institution'])).fetchall()
            for p in learners:
                p['results']=c.execute("SELECT exam,subject,score,maximum FROM department_portal.published_results WHERE institution=%s AND admission=%s ORDER BY exam,subject",(a['institution'],p['admission'])).fetchall()
                p['assignments']=c.execute("SELECT id,subject,title,instructions,due_date FROM department_portal.assignments WHERE institution=%s AND class_name=%s ORDER BY due_date DESC LIMIT 100",(a['institution'],p['class_name'])).fetchall() if p['status']=='active' else []
                p['library_charges']=c.execute("SELECT reason,amount,settled_at FROM department_portal.library_charges WHERE institution=%s AND admission=%s",(a['institution'],p['admission'])).fetchall()
        return learners
    @app.post('/api/learning/library-rates')
    def rates(b:Rate,req:Request):
        a=authorize(req,'Administration',{'Principal','School Administrator'})
        with db() as c:
            c.execute("INSERT INTO department_portal.library_default_rates VALUES(%s,%s,%s) ON CONFLICT(institution) DO UPDATE SET daily_rate=excluded.daily_rate,maximum=excluded.maximum",(a['institution'],b.daily_rate,b.maximum));audit(c,a,'library_rates_updated')
        return {'ok':True}
    @app.post('/api/learning/library-assess')
    def assess(req:Request):
        a=authorize(req,'Library',{'Librarian','Library Manager'})
        with db() as c:
            r=c.execute("SELECT * FROM department_portal.library_default_rates WHERE institution=%s",(a['institution'],)).fetchone()
            if not r:raise HTTPException(409,'Administrator must set overdue rates first')
            result=c.execute("INSERT INTO department_portal.library_charges(institution,admission,accession,loan_key,reason,amount) SELECT institution,admission,accession,id,'overdue',least(%s,(CURRENT_DATE-due_date)*%s) FROM department_portal.library_loans WHERE institution=%s AND returned_at IS NULL AND due_date<CURRENT_DATE AND least(%s,(CURRENT_DATE-due_date)*%s)>0 ON CONFLICT(institution,loan_key) DO NOTHING",(r['maximum'],r['daily_rate'],a['institution'],r['maximum'],r['daily_rate']));audit(c,a,'overdue_charges_assessed')
            return {'created':result.rowcount}

DDL += """CREATE TABLE IF NOT EXISTS department_portal.assignment_submissions(institution text NOT NULL,assignment_id bigint REFERENCES department_portal.assignments(id),admission text NOT NULL,answer text NOT NULL,submitted_at timestamptz DEFAULT now(),score numeric,feedback text,PRIMARY KEY(institution,assignment_id,admission),FOREIGN KEY(institution,admission) REFERENCES department_portal.learner_profiles(institution,admission));"""
class LinkChild(BaseModel):
    identity:str
    admission:str
class Answer(BaseModel):
    assignment_id:int
    admission:str
    answer:str=Field(min_length=1,max_length=20000)
class Mark(BaseModel):
    assignment_id:int
    admission:str
    score:float=Field(ge=0,le=100)
    feedback:str=Field(max_length=5000)
def install_more(app,db,session):
    @app.post('/api/learning/link-child')
    def link(b:LinkChild,req:Request):
        a=session(req)
        if a['department']!='Administration' or a['role'] not in {'Principal','School Administrator'}:raise HTTPException(403,'Permission required')
        i=a['institution']
        with db() as c:
            r=c.execute("SELECT a.id FROM department_portal.accounts a JOIN department_portal.roles r ON r.account_id=a.id WHERE a.institution=%s AND a.identity=%s AND r.department='Learning' AND r.role='Parent'",(i,b.identity.strip().lower())).fetchone()
            if not r or not c.execute("SELECT 1 FROM department_portal.learner_profiles WHERE institution=%s AND admission=%s",(i,b.admission)).fetchone():raise HTTPException(404,'Parent or learner not found')
            c.execute("INSERT INTO department_portal.learner_access VALUES(%s,%s,%s) ON CONFLICT DO NOTHING",(r['id'],i,b.admission))
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,'parent_child_linked','Administration')",(a['id'],))
        return {'ok':True}
    @app.post('/api/learning/submit')
    def submit(b:Answer,req:Request):
        a=session(req);i=a['institution']
        if a['department']!='Learning' or a['role']!='Student':raise HTTPException(403,'Student required')
        with db() as c:
            if not c.execute("SELECT 1 FROM department_portal.learner_access l JOIN department_portal.learner_profiles p USING(institution,admission) JOIN department_portal.assignments s ON s.institution=p.institution AND s.class_name=p.class_name WHERE l.account_id=%s AND p.institution=%s AND p.admission=%s AND p.status='active' AND s.id=%s AND s.due_date>=CURRENT_DATE",(a['id'],i,b.admission,b.assignment_id)).fetchone():raise HTTPException(403,'Assignment unavailable')
            r=c.execute("INSERT INTO department_portal.assignment_submissions(institution,assignment_id,admission,answer) VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING assignment_id",(i,b.assignment_id,b.admission,b.answer)).fetchone()
            if not r:raise HTTPException(409,'Already submitted')
        return {'ok':True}
    @app.get('/api/learning/submissions')
    def submissions(req:Request):
        a=session(req);i=a['institution']
        with db() as c:
            if a['department']=='Learning' and a['role'] in {'Student','Parent'}:
                return c.execute("SELECT s.assignment_id,s.admission,t.title,s.submitted_at,s.score,s.feedback FROM department_portal.assignment_submissions s JOIN department_portal.learner_access l USING(institution,admission) JOIN department_portal.assignments t ON t.id=s.assignment_id WHERE s.institution=%s AND l.account_id=%s ORDER BY s.submitted_at DESC LIMIT 200",(i,a['id'])).fetchall()
            if a['department']=='Exam Analytics' and a['role'] in {'Teacher','Class Teacher','Director of Studies','Examination Officer','Head of Department'}:
                return c.execute("SELECT s.*,t.title FROM department_portal.assignment_submissions s JOIN department_portal.assignments t ON t.id=s.assignment_id WHERE s.institution=%s AND (t.created_by=%s OR %s IN ('Director of Studies','Examination Officer')) ORDER BY s.submitted_at DESC LIMIT 200",(i,a['id'],a['role'])).fetchall()
            raise HTTPException(403,'Permission required')
    @app.post('/api/learning/mark')
    def mark(b:Mark,req:Request):
        a=session(req)
        if a['department']!='Exam Analytics' or a['role'] not in {'Teacher','Class Teacher','Director of Studies','Examination Officer','Head of Department'}:raise HTTPException(403,'Permission required')
        with db() as c:
            r=c.execute("UPDATE department_portal.assignment_submissions s SET score=%s,feedback=%s FROM department_portal.assignments t WHERE t.id=s.assignment_id AND s.institution=%s AND t.institution=s.institution AND s.assignment_id=%s AND s.admission=%s AND (t.created_by=%s OR %s IN ('Director of Studies','Examination Officer')) RETURNING s.assignment_id",(b.score,b.feedback,a['institution'],b.assignment_id,b.admission,a['id'],a['role'])).fetchone()
            if not r:raise HTTPException(404,'Submission unavailable')
            c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,'assignment_marked','Exam Analytics')",(a['id'],))
        return {'ok':True}
