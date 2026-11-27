"""Server-rendered, read-only operations console for the FieldOps team."""

from html import escape


def _text(value):
    return escape(str(value or "—"))


def _count(connection, sql):
    return connection.execute(sql).fetchone()[0]


def _layout(title, body):
    return f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_text(title)} · FieldOps</title><link rel="stylesheet" href="/admin/static/admin.css"></head>
<body><header><a href="/admin" class="brand">FieldOps · Site Operations</a><p>Synthetic data · internal access</p></header>
<main>{body}</main></body></html>"""


def _metric(label, value, hint=""):
    return f'<article class="metric"><span>{_text(label)}</span><strong>{_text(value)}</strong><small>{_text(hint)}</small></article>'


def overview_page(connection):
    projects = _count(connection, "SELECT count(*) FROM projects")
    users = _count(connection, "SELECT count(*) FROM users")
    members = _count(connection, "SELECT count(*) FROM memberships")
    tasks = _count(connection, "SELECT count(*) FROM tasks")
    completed = _count(connection, "SELECT count(*) FROM tasks WHERE status='completed'")
    inspections = _count(connection, "SELECT count(*) FROM inspections WHERE id NOT IN (SELECT inspection_id FROM inspection_cancellations)")
    notes = _count(connection, "SELECT count(*) FROM site_notes")
    messages = _count(connection, "SELECT count(*) FROM messages")
    delivery = _count(connection, "SELECT count(*) FROM outbox WHERE sent_at IS NOT NULL")
    rate = "—" if not tasks else f"{completed / tasks:.0%}"
    rows = connection.execute(
        """SELECT f.id,f.name,f.created_at,GROUP_CONCAT(DISTINCT oa.name) AS worksite,
              count(DISTINCT m.user_id) AS member_count,
              count(DISTINCT t.id) FILTER (WHERE t.status != 'completed') AS active_tasks,
              count(DISTINCT a.id) AS inspections, count(DISTINCT n.id) AS notes
           FROM projects f
           LEFT JOIN worksites oa ON oa.project_id=f.id
           LEFT JOIN memberships m ON m.project_id=f.id
           LEFT JOIN tasks t ON t.project_id=f.id
           LEFT JOIN inspections a ON a.project_id=f.id AND a.id NOT IN (SELECT inspection_id FROM inspection_cancellations)
           LEFT JOIN site_notes n ON n.project_id=f.id
           GROUP BY f.id ORDER BY f.created_at DESC"""
    ).fetchall()
    project_rows = "".join(
        f"<tr><td><a href='/admin/projects/{_text(r['id'])}'>{_text(r['name'])}</a></td>"
        f"<td>{_text(r['worksite'])}</td><td>{r['member_count']}</td>"
        f"<td>{r['active_tasks']}</td><td>{r['inspections']}</td><td>{r['notes']}</td>"
        f"<td>{_text(r['created_at'])}</td></tr>"
        for r in rows
    ) or '<tr><td colspan="7" class="empty">Aún no hay familias creadas.</td></tr>'
    body = f"""<section class="hero"><div><p class="eyebrow">VISTA INTERNA</p><h1>Panorama de familias</h1><p>Seguimiento operativo, de solo lectura. No se muestran conversaciones ni contenido de notas.</p></div></section>
<section class="metrics">{_metric('Familias', projects, 'registros creados')}{_metric('Usuarios', users, f'{members} membresías activas')}{_metric('Tareas completadas', rate, f'{completed} de {tasks}')}{_metric('Citas', inspections, f'{notes} notas registradas')}{_metric('Mensajes recibidos', messages, f'{delivery} entregas enviadas')}</section>
<section><div class="section-heading"><div><p class="eyebrow">REGISTRO</p><h2>Familias creadas</h2></div><p>{projects} en total</p></div>
<div class="table-wrap"><table><thead><tr><th>Familia</th><th>Personas mayores</th><th>Miembros</th><th>Tareas activas</th><th>Citas</th><th>Notas</th><th>Creada</th></tr></thead><tbody>{project_rows}</tbody></table></div></section>"""
    return _layout("Operaciones", body)


def project_detail_page(connection, project_id):
    project = connection.execute(
        """SELECT f.id,f.name,f.timezone,f.created_at,GROUP_CONCAT(DISTINCT oa.name) AS worksites,
                  MAX(oa.consented_at) AS consented_at
           FROM projects f LEFT JOIN worksites oa ON oa.project_id=f.id
           WHERE f.id=? GROUP BY f.id""",
        (project_id,),
    ).fetchone()
    if not project:
        return None
    members = connection.execute(
        """SELECT u.name,u.phone_number,u.language,m.role,m.persona,m.joined_at,
                  (SELECT GROUP_CONCAT(o.name || ': ' || CASE
                       WHEN r.relationship='not recorded' THEN 'sin registrar'
                       ELSE r.relationship END, '; ')
                   FROM member_relationships r JOIN worksites o ON o.id=r.worksite_id
                   WHERE r.user_id=m.user_id) AS relationships
           FROM memberships m JOIN users u ON u.id=m.user_id WHERE m.project_id=?
           ORDER BY m.joined_at,u.id""",
        (project_id,),
    ).fetchall()
    member_rows = "".join(
        f"<tr><td>{_text(r['name'])}</td><td>{_text(r['phone_number'])}</td><td>{_text(r['role'])}</td>"
        f"<td>{_text(r['persona'])}</td><td>{_text(r['relationships'])}</td>"
        f"<td>{_text(r['language'])}</td><td>{_text(r['joined_at'])}</td></tr>"
        for r in members
    ) or '<tr><td colspan="7" class="empty">No hay miembros activos.</td></tr>'
    stats = connection.execute(
        """SELECT (SELECT count(*) FROM tasks WHERE project_id=?) AS tasks,
              (SELECT count(*) FROM tasks WHERE project_id=? AND status='completed') AS completed,
              (SELECT count(*) FROM inspections WHERE project_id=? AND id NOT IN (SELECT inspection_id FROM inspection_cancellations)) AS inspections,
              (SELECT count(*) FROM site_notes WHERE project_id=?) AS notes""",
        (project_id, project_id, project_id, project_id),
    ).fetchone()
    body = f"""<a class="back" href="/admin">← Todas las familias</a><section class="hero detail"><div><p class="eyebrow">FAMILIA</p><h1>{_text(project['name'])}</h1><p>Personas a quienes acompañan: <strong>{_text(project['worksites'])}</strong> · zona horaria: {_text(project['timezone'])}</p><p class="muted">Creada: {_text(project['created_at'])} · consentimiento registrado: {_text(project['consented_at'])}</p></div></section>
<section class="metrics">{_metric('Miembros activos', len(members))}{_metric('Tareas', stats['tasks'], f"{stats['completed']} completadas")}{_metric('Citas', stats['inspections'])}{_metric('Notas', stats['notes'], 'contenido no expuesto')}</section>
<section><div class="section-heading"><div><p class="eyebrow">ACCESO</p><h2>Usuarios asociados</h2></div><p>Solo miembros vigentes</p></div><div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Teléfono</th><th>Rol</th><th>Perfil</th><th>Relación con cada persona</th><th>Idioma</th><th>Se unió</th></tr></thead><tbody>{member_rows}</tbody></table></div></section>"""
    return _layout(project["name"], body)
