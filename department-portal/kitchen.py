from datetime import datetime, timezone
from decimal import Decimal
from typing import Literal
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
DDL="""CREATE TABLE IF NOT EXISTS department_portal.meal_learners(institution text, admission text, active boolean NOT NULL DEFAULT true, breakfast boolean NOT NULL DEFAULT true,lunch boolean NOT NULL DEFAULT true,supper boolean NOT NULL DEFAULT true, PRIMARY KEY(institution,admission));
CREATE TABLE IF NOT EXISTS department_portal.meal_leave(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,admission text NOT NULL,reason text NOT NULL,requested_by bigint NOT NULL,approved_by bigint,departed_at timestamptz,returned_at timestamptz,created_at timestamptz DEFAULT now(),FOREIGN KEY(institution,admission) REFERENCES department_portal.meal_learners(institution,admission));
CREATE UNIQUE INDEX IF NOT EXISTS meal_open_leave ON department_portal.meal_leave(institution,admission) WHERE returned_at IS NULL;
CREATE TABLE IF NOT EXISTS department_portal.meal_recipes(institution text,meal text,ingredient text,unit text,portion numeric(12,4) NOT NULL CHECK(portion>0),unit_cost numeric(12,2) NOT NULL CHECK(unit_cost>=0),PRIMARY KEY(institution,meal,ingredient,unit));
CREATE TABLE IF NOT EXISTS department_portal.meal_plans(id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,institution text NOT NULL,meal text NOT NULL,service_at timestamptz NOT NULL,headcount integer NOT NULL,ingredients jsonb NOT NULL,created_by bigint NOT NULL,created_at timestamptz DEFAULT now());"""
class Learner(BaseModel):
    admission:str=Field(min_length=1,max_length=80)
    active:bool=True
    breakfast:bool=True
    lunch:bool=True
    supper:bool=True
class Leave(BaseModel):
    admission:str
    reason:Literal['fees','medical','personal','official','other']
class Recipe(BaseModel):
    meal:Literal['breakfast','lunch','supper']
    ingredient:str=Field(min_length=1,max_length=100)
    unit:Literal['kg','litre','piece']
    portion:Decimal=Field(gt=0,max_digits=12,decimal_places=4)
    unit_cost:Decimal=Field(ge=0,max_digits=12,decimal_places=2)
class Plan(BaseModel):
    meal:Literal['breakfast','lunch','supper']
    service_at:datetime
def install(app,db,session):
    from psycopg import sql
    from psycopg.types.json import Jsonb
    def auth(req,depts):
        a=session(req)
        if a['department'] not in depts:raise HTTPException(403,'Department access required')
        return a
    def audit(c,a,action):
        c.execute("INSERT INTO department_portal.audit(account_id,action,department) VALUES(%s,%s,%s)",(a['id'],action,a['department']))
    @app.post('/api/kitchen/learners')
    def learner(b:Learner,req:Request):
        a=auth(req,{'Administration'})
        if a['role'] not in {'School Administrator','Principal','Deputy Principal','Secretary','Super Administrator'}:raise HTTPException(403,'Registry permission required')
        with db() as c:
            c.execute("INSERT INTO department_portal.meal_learners VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(institution,admission) DO UPDATE SET active=excluded.active,breakfast=excluded.breakfast,lunch=excluded.lunch,supper=excluded.supper",(a['institution'],b.admission,b.active,b.breakfast,b.lunch,b.supper));audit(c,a,'meal_learner_updated')
        return {'ok':True}
    @app.post('/api/kitchen/leave')
    def leave(b:Leave,req:Request):
        a=auth(req,{'Finance','Administration'})
        if a['role'] not in {'Bursar','Finance Officer','Accountant','Principal','Deputy Principal','School Administrator','Secretary'}:raise HTTPException(403,'Leave permission required')
        if a['department']=='Finance' and b.reason!='fees':raise HTTPException(403,'Finance may request fee-related leave only')
        with db() as c:
            if not c.execute("SELECT 1 FROM department_portal.meal_learners WHERE institution=%s AND admission=%s AND active",(a['institution'],b.admission)).fetchone():raise HTTPException(404,'Learner not found')
            r=c.execute("INSERT INTO department_portal.meal_leave(institution,admission,reason,requested_by) VALUES(%s,%s,%s,%s) ON CONFLICT(institution,admission) WHERE returned_at IS NULL DO NOTHING RETURNING id",(a['institution'],b.admission,b.reason,a['id'])).fetchone()
            if not r:raise HTTPException(409,'Open leave already exists')
            audit(c,a,'leave_requested')
        return r
    @app.get('/api/kitchen/leave')
    def leaves(req:Request):
        a=auth(req,{'Administration','Finance'})
        with db() as c:return c.execute("SELECT id,admission,reason,approved_by,departed_at,returned_at FROM department_portal.meal_leave WHERE institution=%s ORDER BY id DESC LIMIT 200",(a['institution'],)).fetchall()
    @app.post('/api/kitchen/leave/{id}/{action}')
    def transition(id:int,action:Literal['approve','depart','return'],req:Request):
        a=auth(req,{'Administration'})
        if a['role'] not in {'Principal','Deputy Principal','School Administrator'}:raise HTTPException(403,'Approval permission required')
        updates={'approve':("approved_by=%s","approved_by IS NULL AND departed_at IS NULL",[a['id']]),'depart':("departed_at=now()","approved_by IS NOT NULL AND departed_at IS NULL",[]),'return':("returned_at=now()","departed_at IS NOT NULL AND returned_at IS NULL",[])}
        assignment,condition,args=updates[action]
        with db() as c:
            r=c.execute("UPDATE department_portal.meal_leave SET "+assignment+" WHERE institution=%s AND id=%s AND "+condition+" RETURNING id",(*args,a['institution'],id)).fetchone()
            if not r:raise HTTPException(409,'Invalid leave transition')
            audit(c,a,'leave_'+action)
        return r
    @app.post('/api/kitchen/recipes')
    def recipe(b:Recipe,req:Request):
        a=auth(req,{'Kitchen'})
        if a['role'] not in {'Catering Manager','Head Cook','Food Consumption Officer'}:raise HTTPException(403,'Recipe permission required')
        with db() as c:
            c.execute("INSERT INTO department_portal.meal_recipes VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(institution,meal,ingredient,unit) DO UPDATE SET portion=excluded.portion,unit_cost=excluded.unit_cost",(a['institution'],b.meal,b.ingredient,b.unit,b.portion,b.unit_cost));audit(c,a,'recipe_updated')
        return {'ok':True}
    def calculate(c,i,b):
        if b.service_at.tzinfo is None:raise HTTPException(422,'Timezone required')
        n=c.execute(sql.SQL("SELECT count(*) AS n FROM department_portal.meal_learners l WHERE institution=%s AND active AND {} AND NOT EXISTS(SELECT 1 FROM department_portal.meal_leave x WHERE x.institution=l.institution AND x.admission=l.admission AND x.departed_at<=%s AND (x.returned_at IS NULL OR x.returned_at>%s))").format(sql.Identifier(b.meal)),(i,b.service_at,b.service_at)).fetchone()['n']
        rows=c.execute("SELECT ingredient,unit,portion,unit_cost FROM department_portal.meal_recipes WHERE institution=%s AND meal=%s ORDER BY ingredient",(i,b.meal)).fetchall()
        items=[{'ingredient':r['ingredient'],'unit':r['unit'],'quantity':str(r['portion']*n),'estimated_cost':str((r['portion']*n*r['unit_cost']).quantize(Decimal('.01')))} for r in rows]
        return {'headcount':n,'ingredients':items,'estimated_cost':str(sum((Decimal(r['estimated_cost']) for r in items),Decimal(0)))}
    @app.post('/api/kitchen/quantify')
    def quantify(b:Plan,req:Request):
        a=auth(req,{'Kitchen','Stores','Finance','Administration'})
        with db() as c:return calculate(c,a['institution'],b)
    @app.post('/api/kitchen/plans')
    def plan(b:Plan,req:Request):
        a=auth(req,{'Kitchen'})
        if a['role'] not in {'Catering Manager','Head Cook','Food Consumption Officer'}:raise HTTPException(403,'Plan permission required')
        with db() as c:
            result=calculate(c,a['institution'],b)
            if not result['ingredients']:raise HTTPException(422,'Configure recipe first')
            r=c.execute("INSERT INTO department_portal.meal_plans(institution,meal,service_at,headcount,ingredients,created_by) VALUES(%s,%s,%s,%s,%s,%s) RETURNING id",(a['institution'],b.meal,b.service_at,result['headcount'],Jsonb(result),a['id'])).fetchone();audit(c,a,'meal_plan_saved')
        return {**r,**result}
    @app.get('/api/kitchen/plans')
    def plans(req:Request):
        a=auth(req,{'Kitchen','Stores','Finance','Administration'})
        with db() as c:return c.execute("SELECT id,meal,service_at,headcount,ingredients FROM department_portal.meal_plans WHERE institution=%s ORDER BY id DESC LIMIT 100",(a['institution'],)).fetchall()
