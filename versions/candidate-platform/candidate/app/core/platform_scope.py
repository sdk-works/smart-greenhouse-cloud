"""Apply account scope to ORM reads and legacy SQL reads in one request context.

Unknown raw SQL and raw writes fail closed for business accounts. Device ingestion
and background jobs have no human request principal and retain their own auth.
"""
from fastapi import HTTPException
from sqlalchemy import event, select, or_, and_, text
from sqlalchemy.orm import Session, with_loader_criteria
from sqlalchemy.sql.elements import TextClause
from app.core.platform_policy import current_principal, DEFAULT_COMPANY
from sqlglot.dialects.postgres import Postgres


class ScopedPostgres(Postgres):
    class Generator(Postgres.Generator):
        def placeholder_sql(self, expression):
            return ':' + expression.name if expression.this else '?'


def company_predicate(column, p):
    if p.platform_operator:
        return None
    return or_(column == p.company_id, column.is_(None)) if p.company_id == DEFAULT_COMPANY else column == p.company_id


def greenhouse_predicate(model, p):
    cond = company_predicate(model.company_id, p)
    if p.greenhouse_ids is not None:
        ids = model.id.in_(p.greenhouse_ids)
        cond = ids if cond is None else and_(cond, ids)
    return cond


def device_reference(model):
    """Keep UUID foreign keys distinct from the firmware's business device codes."""
    from app.models.models import Device
    for name in ('device_id','bound_device_id','robot_id','device_pk'):
        if not hasattr(model,name):
            continue
        column=getattr(model,name)
        targets={fk.target_fullname for fk in column.property.columns[0].foreign_keys}
        target=Device.id if 'devices.id' in targets or name=='device_pk' else Device.device_id
        return column,target
    return None


def orm_predicate(model, p):
    from app.models.models import Greenhouse, Device
    name = model.__tablename__
    if name == "greenhouses":
        return greenhouse_predicate(model, p)
    conds = []
    if hasattr(model, "company_id"):
        c = company_predicate(model.company_id, p)
        if c is not None:
            conds.append(c)
    if name == "companies" and not p.platform_operator:
        conds.append(model.id == p.company_id)
    gh_scope = greenhouse_predicate(Greenhouse, p)
    if gh_scope is not None:
        allowed = select(Greenhouse.id).where(gh_scope)
        if hasattr(model, "greenhouse_id"):
            conds.append(model.greenhouse_id.in_(allowed))
        elif name != "devices":
            ref=device_reference(model)
            if ref is not None:
                column,target=ref
                conds.append(column.in_(select(target).where(Device.greenhouse_id.in_(allowed))))
    return and_(*conds) if conds else None


def scoped_sql(statement, p):
    import sqlglot
    from sqlglot import exp
    from app.core.database import Base
    from app.models.models import Greenhouse, Device
    try:
        trees = sqlglot.parse(statement.text, read="postgres")
    except sqlglot.errors.ParseError:
        raise HTTPException(403, "此查询尚未通过数据范围校验")
    if len(trees) != 1 or not isinstance(trees[0], (exp.Select, exp.Union)):
        raise HTTPException(403, "此操作需要使用已校验数据范围的业务接口")
    tree = trees[0]
    cte_names = {x.alias_or_name for x in tree.find_all(exp.CTE)}
    sources = {}
    for mapper in Base.registry.mappers:
        model = mapper.class_
        predicate = orm_predicate(model, p)
        if predicate is not None:
            q = select(model.__table__).where(predicate)
            sources[model.__tablename__] = str(q.compile(compile_kwargs={"literal_binds": True}))
    allowed_gh = select(Greenhouse.id)
    predicate = greenhouse_predicate(Greenhouse, p)
    if predicate is not None:
        allowed_gh = allowed_gh.where(predicate)
    gh_sql = str(allowed_gh.compile(compile_kwargs={"literal_binds": True}))
    sources["camera_photos"] = (
        "SELECT cp_scope.* FROM camera_photos cp_scope JOIN devices d_scope "
        "ON d_scope.device_id=cp_scope.camera_id "
        f"WHERE d_scope.greenhouse_id IN ({gh_sql})"
    )
    # 照片目录删除标记表是全局 side-table（无 company_id/greenhouse_id 列，
    # 以 source+photo_id 全局唯一），仅用于可见性过滤；显式声明为只读全局源，
    # 避免统一平台模式下 photo-catalog 可见性/目录查询被 scoped_sql 403。
    sources["photo_catalog_deletions"] = "SELECT * FROM photo_catalog_deletions"
    sources["dtu_v2_binding"] = (
        "SELECT b_scope.* FROM dtu_v2_binding b_scope JOIN devices d_scope "
        "ON d_scope.device_id=b_scope.device_id "
        f"WHERE d_scope.greenhouse_id IN ({gh_sql})"
    )
    # Capture the original tables before inserting already-scoped subqueries.
    for table in list(tree.find_all(exp.Table)):
        name = table.name
        if table.db or table.catalog:
            raise HTTPException(403, "不允许跨数据库查询")
        if name in cte_names:
            if name in sources:
                raise HTTPException(403, "查询别名与受保护资源冲突")
            continue
        if name not in sources:
            raise HTTPException(403, "此查询尚未声明账号数据范围")
        subquery = sqlglot.parse_one(sources[name], read="postgres").subquery(table.alias_or_name)
        table.replace(subquery)
    # Preserve PostgreSQL date/interval semantics while retaining SQLAlchemy binds.
    rewritten = text(tree.sql(dialect=ScopedPostgres))
    if statement._bindparams:
        rewritten = rewritten.bindparams(*statement._bindparams.values())
    return rewritten


@event.listens_for(Session, "do_orm_execute")
def account_scoped_statement(state):
    p = current_principal.get()
    if p is None or (p.platform_operator and p.greenhouse_ids is None):
        return
    if isinstance(state.statement, TextClause):
        state.statement = scoped_sql(state.statement, p)
        return
    from app.core.database import Base
    statement = state.statement
    if state.is_update:
        keys = {getattr(k, 'key', str(k)) for k in (getattr(statement, '_values', None) or {})}
        if keys & {'company_id', 'greenhouse_id', 'device_id'}:
            raise HTTPException(403, "变更数据归属需要使用逐条校验的业务接口")
    if state.is_select or state.is_update or state.is_delete:
        for mapper in Base.registry.mappers:
            model = mapper.class_
            predicate = orm_predicate(model, p)
            if predicate is not None:
                statement = statement.options(with_loader_criteria(model, predicate, include_aliases=True))
        state.statement = statement


@event.listens_for(Session, "before_flush")
def validate_scope_writes(session, flush_context, instances):
    p = current_principal.get()
    if p is None or (p.platform_operator and p.greenhouse_ids is None):
        return
    from app.models.models import Greenhouse, Device
    gh_condition = greenhouse_predicate(Greenhouse, p)
    for obj in list(session.new) + list(session.dirty):
        if hasattr(obj, "company_id") and not p.platform_operator:
            company = obj.company_id
            if company != p.company_id and not (company is None and p.company_id == DEFAULT_COMPANY):
                raise HTTPException(403, "不能把数据写入其他公司")
        if isinstance(obj, Greenhouse):
            if p.greenhouse_ids is not None and obj.id not in p.greenhouse_ids:
                raise HTTPException(403, "棚区超出账号数据范围")
        elif getattr(obj, "greenhouse_id", None):
            q = select(Greenhouse.id).where(Greenhouse.id == obj.greenhouse_id)
            if gh_condition is not None:
                q = q.where(gh_condition)
            if session.connection().execute(q).first() is None:
                raise HTTPException(403, "不能关联未授权棚区")
        else:
            ref=device_reference(type(obj))
            if ref is None:
                continue
            column,target=ref
            value=getattr(obj,column.key,None)
            if not value:
                continue
            q = select(Device.id).join(Greenhouse, Device.greenhouse_id == Greenhouse.id).where(target == value)
            if gh_condition is not None:
                q = q.where(gh_condition)
            if session.connection().execute(q).first() is None:
                raise HTTPException(403, "不能关联未授权设备")
