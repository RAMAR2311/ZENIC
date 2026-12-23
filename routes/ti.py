"""
routes/ti.py — Módulo de TI: Conexiones, Uptime & Tickets de Cambios
====================================================================
Gestiona las solicitudes técnicas creadas por Operaciones para los clientes
y centraliza los accesos a instancias y monitor de estado.
Incluye optimización y compresión automática de imágenes y videos adjuntos.
"""

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta
from PIL import Image, ImageOps
from werkzeug.utils import secure_filename

from flask import Blueprint, render_template, request, flash, redirect, url_for, abort, current_app, jsonify
from flask_login import login_required, current_user

from models import db, TicketCambio, TicketComentario, Local, User, BitacoraCliente, obtener_hora_bogota
from decorators import ti_required, tickets_access_required, admin_required

ti_bp = Blueprint("ti_bp", __name__, url_prefix="/ti")

EXTENSIONES_IMAGENES = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
EXTENSIONES_VIDEOS = {".mp4", ".mov", ".avi", ".mkv", ".webm"}
MAX_FILE_SIZE = 45 * 1024 * 1024  # 45 MB máximo antes de compresión


def optimizar_imagen(input_file, output_path, max_dim=1280, quality=80):
    """
    Redimensiona y comprime una imagen a formato JPEG o WebP optimizado
    manteniendo la proporción y corrigiendo la rotación EXIF si viene de celular.
    """
    img = Image.open(input_file)
    # Corregir orientación de fotos tomadas con móvil (cámara vertical/horizontal)
    img = ImageOps.exif_transpose(img)

    if img.mode in ("RGBA", "P"):
        img = img.convert("RGB")

    width, height = img.size
    if width > max_dim or height > max_dim:
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

    img.save(output_path, "JPEG", optimize=True, quality=quality)


def optimizar_video(input_path, output_path):
    """
    Intenta comprimir video usando ffmpeg si está disponible en el servidor.
    Reduce resolución a máx 720p y usa H.264/AAC con CRF 28 para reducir peso drásticamente.
    Si ffmpeg no está disponible, se copia el video original directamente.
    """
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        shutil.copyfile(input_path, output_path)
        return

    # Comando ffmpeg para reducción de tamaño eficiente
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i", input_path,
        "-vcodec", "libx264",
        "-crf", "28",
        "-preset", "faster",
        "-vf", "scale='min(1280,iw)':-2",
        "-acodec", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        output_path
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
        if res.returncode != 0 or not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            shutil.copyfile(input_path, output_path)
    except Exception:
        shutil.copyfile(input_path, output_path)


def procesar_adjunto_ticket(archivo):
    """
    Valida, comprime y almacena el archivo adjunto (imagen o video).
    Retorna tupla: (nombre_archivo_final, tipo_adjunto)
    """
    if not archivo or not archivo.filename:
        return None, None

    filename_orig = secure_filename(archivo.filename)
    if not filename_orig:
        return None, None

    _, ext = os.path.splitext(filename_orig)
    ext = ext.lower()

    if ext not in EXTENSIONES_IMAGENES and ext not in EXTENSIONES_VIDEOS:
        raise ValueError("Formato de archivo no permitido. Solo se aceptan imágenes (JPG, PNG, WEBP) o videos (MP4, MOV, WEBM).")

    upload_folder = current_app.config.get("TICKETS_UPLOAD_FOLDER")
    os.makedirs(upload_folder, exist_ok=True)

    timestamp = obtener_hora_bogota().strftime("%Y%m%d%H%M%S")

    if ext in EXTENSIONES_IMAGENES:
        filename_final = f"ticket_{timestamp}_{filename_orig[:20]}.jpg"
        output_path = os.path.join(upload_folder, filename_final)
        optimizar_imagen(archivo.stream, output_path)
        return filename_final, "imagen"

    elif ext in EXTENSIONES_VIDEOS:
        temp_input_filename = f"temp_{timestamp}_{filename_orig}"
        temp_input_path = os.path.join(upload_folder, temp_input_filename)
        archivo.save(temp_input_path)

        filename_final = f"ticket_{timestamp}_{os.path.splitext(filename_orig)[0][:20]}.mp4"
        output_path = os.path.join(upload_folder, filename_final)

        try:
            optimizar_video(temp_input_path, output_path)
        finally:
            if os.path.exists(temp_input_path):
                try:
                    os.remove(temp_input_path)
                except OSError:
                    pass

        return filename_final, "video"

    return None, None


@ti_bp.route("/tickets", methods=["GET"])
@login_required
@tickets_access_required
def tickets():
    """
    Módulo Universal de Tickets en 3 etapas:
    1. Responsable Asignado (Soporte) -> Por Validar (solo Operaciones/Admin)
    2. Validación -> Entrega al Cliente (Operaciones/Admin) o Devolver a Soporte (Pendiente)
    3. Entrega al Cliente -> Presentado y Finalizado (Resuelto) o Devolver a Soporte
    """
    estado_filtro = request.args.get("estado", "")
    local_filtro = request.args.get("local_id", "")
    vista_activa = request.args.get("vista", "") # 'mis_asignados', 'por_validar', 'pendiente_cliente', 'cerrados', 'todos'

    query = TicketCambio.query.order_by(
        TicketCambio.fecha_creacion.desc(),
        TicketCambio.id.desc()
    )

    if estado_filtro:
        query = query.filter_by(estado=estado_filtro)
    if local_filtro and local_filtro.isdigit():
        query = query.filter_by(local_id=int(local_filtro))

    tickets_list = query.all()
    locales = Local.query.order_by(Local.nombre_marca).all()
    usuarios = User.query.order_by(User.nombre).all()
    usuarios_operaciones_admin = [u for u in usuarios if u.rol in ("admin", "operaciones_finanzas")]

    # Subconjuntos personalizados para el usuario actual y cada etapa
    mis_asignados = [
        t for t in tickets_list
        if t.asignado_id == current_user.id and t.estado in ("Pendiente", "En Desarrollo", "Requiere Ajustes")
    ]
    por_validar_mios = [
        t for t in tickets_list
        if t.estado == "Por Validar" and (
            t.validador_id == current_user.id
            or (not t.validador_id and t.solicitante_id == current_user.id)
            or current_user.rol == "admin"
        )
    ]
    pendientes_cliente = [t for t in tickets_list if t.estado == "Pendiente Cliente"]
    cerrados_completos = [t for t in tickets_list if t.estado == "Resuelto"]

    mis_entregas_cliente = [
        t for t in pendientes_cliente
        if t.responsable_entrega_id == current_user.id
        or (not t.responsable_entrega_id and t.solicitante_id == current_user.id)
    ]

    if not vista_activa:
        if len(mis_asignados) > 0 and current_user.rol in ("ti", "marketing"):
            vista_activa = "mis_asignados"
        elif len(por_validar_mios) > 0:
            vista_activa = "por_validar"
        elif len(mis_entregas_cliente) > 0:
            vista_activa = "pendiente_cliente"
        else:
            vista_activa = "todos"

    # Métricas rápidas
    total_pendientes = TicketCambio.query.filter(TicketCambio.estado.in_(["Pendiente", "En Desarrollo", "Requiere Ajustes"])).count()
    total_por_validar = TicketCambio.query.filter_by(estado="Por Validar").count()
    total_pendiente_cliente = TicketCambio.query.filter_by(estado="Pendiente Cliente").count()
    total_urgentes = TicketCambio.query.filter(TicketCambio.prioridad == "Urgente", TicketCambio.estado != "Resuelto").count()
    total_resueltos = TicketCambio.query.filter_by(estado="Resuelto").count()

    return render_template(
        "ti/tickets.html",
        tickets=tickets_list,
        mis_asignados=mis_asignados,
        por_validar_mios=por_validar_mios,
        pendientes_cliente=pendientes_cliente,
        cerrados_completos=cerrados_completos,
        vista_activa=vista_activa,
        locales=locales,
        usuarios=usuarios,
        usuarios_ti=usuarios,
        usuarios_operaciones_admin=usuarios_operaciones_admin,
        total_pendientes=total_pendientes,
        total_por_validar=total_por_validar,
        total_pendiente_cliente=total_pendiente_cliente,
        total_urgentes=total_urgentes,
        total_resueltos=total_resueltos,
        hoy_iso=obtener_hora_bogota().strftime("%Y-%m-%d"),
        estado_filtro=estado_filtro,
        local_filtro=local_filtro
    )


@ti_bp.route("/tickets/nuevo", methods=["POST"])
@login_required
@tickets_access_required
def nuevo_ticket():
    """Creación de un nuevo ticket de soporte por parte de Operaciones o Admin con soporte de múltiples adjuntos multimedia."""
    titulo = request.form.get("titulo", "").strip()
    descripcion = request.form.get("descripcion", "").strip()
    local_id = request.form.get("local_id")
    asignado_id = request.form.get("asignado_id")
    categoria = request.form.get("categoria", "Soporte")
    prioridad = request.form.get("prioridad", "Media")
    archivos_adjuntos = request.files.getlist("adjunto")

    if not titulo or not descripcion:
        flash("El título y la descripción son obligatorios.", "error")
        return redirect(url_for("ti_bp.tickets"))

    adjuntos_procesados = []

    for archivo in archivos_adjuntos:
        if archivo and archivo.filename:
            try:
                ruta, tipo = procesar_adjunto_ticket(archivo)
                if ruta:
                    adjuntos_procesados.append({"ruta": ruta, "tipo": tipo})
            except ValueError as e:
                flash(str(e), "error")
                return redirect(url_for("ti_bp.tickets"))
            except Exception as e:
                flash(f"Error procesando archivo '{archivo.filename}': {str(e)}", "error")
                return redirect(url_for("ti_bp.tickets"))

    adjunto_ruta = None
    adjunto_tipo = None

    if adjuntos_procesados:
        if len(adjuntos_procesados) == 1:
            adjunto_ruta = adjuntos_procesados[0]["ruta"]
            adjunto_tipo = adjuntos_procesados[0]["tipo"]
        else:
            adjunto_ruta = json.dumps(adjuntos_procesados)
            adjunto_tipo = "multiple"

    ticket = TicketCambio(
        titulo=titulo,
        descripcion=descripcion,
        local_id=int(local_id) if local_id else None,
        asignado_id=int(asignado_id) if (asignado_id and asignado_id.strip()) else None,
        categoria=categoria,
        prioridad=prioridad,
        solicitante_id=current_user.id,
        estado="Pendiente",
        adjunto_ruta=adjunto_ruta,
        adjunto_tipo=adjunto_tipo
    )

    db.session.add(ticket)
    db.session.flush()

    if ticket.local_id:
        db.session.add(BitacoraCliente(
            local_id=ticket.local_id,
            user_id=current_user.id,
            tipo="Ticket",
            titulo=f"Ticket #{ticket.id} creado: {ticket.titulo}",
            detalle=f"Categoría: {ticket.categoria} · Prioridad: {ticket.prioridad} · {ticket.descripcion[:160]}"
        ))

    db.session.commit()

    flash(f"Ticket #{ticket.id} registrado correctamente.", "success")
    next_url = request.form.get("next_url")
    if next_url:
        return redirect(next_url)
    return redirect(url_for("ti_bp.tickets"))


def _archivar_notas_legacy_si_faltan(ticket):
    """
    Si un ticket anterior a la tabla de historial tiene notas en las columnas resumen
    y aún no tiene registros en tickets_comentarios, las archiva antes de agregar una nueva entrada.
    """
    if ticket.comentarios:
        return

    if ticket.notas_resolucion and ticket.notas_resolucion.strip():
        db.session.add(TicketComentario(
            ticket_id=ticket.id,
            autor_id=ticket.asignado_id,
            tipo="solucion",
            estado_resultante="Por Validar",
            mensaje=ticket.notas_resolucion.strip(),
            fecha_creacion=ticket.fecha_creacion or obtener_hora_bogota(),
        ))

    if ticket.notas_validacion and ticket.notas_validacion.strip():
        db.session.add(TicketComentario(
            ticket_id=ticket.id,
            autor_id=ticket.solicitante_id,
            tipo="validacion_ok" if ticket.validado_por_solicitante else "ajuste_solicitado",
            estado_resultante=ticket.estado,
            mensaje=ticket.notas_validacion.strip(),
            fecha_creacion=ticket.fecha_actualizacion or obtener_hora_bogota(),
        ))


@ti_bp.route("/tickets/<int:ticket_id>/actualizar", methods=["POST"])
@login_required
@tickets_access_required
def actualizar_ticket(ticket_id):
    """
    Etapa 1 — Panel del Responsable Asignado (Soporte):
    - Solo permite cambiar hasta 'Por Validar' (Pendiente, En Desarrollo, Por Validar).
      Nunca puede marcar 'Resuelto' definitivo ni saltar a cliente directo.
    - Al enviar a validación ('Por Validar'), solo puede asignarse a un perfil Operaciones o Admin.
    - Agrega resúmenes de solución o ajustes al historial sin borrar lo previo.
    """
    ticket = TicketCambio.query.get_or_404(ticket_id)
    estado_anterior = ticket.estado

    estado_override = request.form.get("estado_override", "").strip()
    nuevo_estado = estado_override or request.form.get("estado", "").strip()
    asignado_id = request.form.get("asignado_id")
    validador_id = request.form.get("validador_id")
    notas = request.form.get("notas_resolucion")

    # Bloqueo estricto: desde Etapa 1 no se puede dar Resuelto definitivo
    estados_etapa_1 = {"Pendiente", "En Desarrollo", "Requiere Ajustes", "Por Validar"}
    if nuevo_estado and nuevo_estado not in estados_etapa_1:
        msg_err = "El cierre definitivo solo se realiza desde el módulo de Entrega al Cliente (Paso 3)."
        if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.accept_mimetypes.best == "application/json":
            return jsonify({"ok": False, "mensaje": msg_err}), 400
        flash(msg_err, "error")
        return redirect(url_for("ti_bp.tickets"))

    # Validar destinatario si envía a validación (solo operaciones_finanzas o admin)
    if nuevo_estado == "Por Validar":
        if validador_id and validador_id.strip().isdigit():
            val_user = db.session.get(User, int(validador_id.strip()))
            if not val_user or val_user.rol not in ("operaciones_finanzas", "admin"):
                msg_err = "La validación solo se puede enviar a usuarios con perfil Operaciones o Administrador."
                if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.accept_mimetypes.best == "application/json":
                    return jsonify({"ok": False, "mensaje": msg_err}), 400
                flash(msg_err, "error")
                return redirect(url_for("ti_bp.tickets"))
            ticket.validador_id = val_user.id
        elif not ticket.validador_id:
            if ticket.solicitante and ticket.solicitante.rol in ("operaciones_finanzas", "admin"):
                ticket.validador_id = ticket.solicitante.id
            else:
                fallback_val = User.query.filter(User.rol.in_(["operaciones_finanzas", "admin"])).first()
                if fallback_val:
                    ticket.validador_id = fallback_val.id

        # Asegurar registro de quien estuvo trabajando el soporte si no estaba asignado
        if not ticket.asignado_id:
            ticket.asignado_id = current_user.id

    if nuevo_estado:
        ticket.estado = nuevo_estado
        ticket.fecha_cierre = None
        ticket.validado_por_solicitante = False

    if asignado_id is not None and (current_user.rol in ["admin", "operaciones_finanzas", "ti"] or ticket.solicitante_id == current_user.id):
        ticket.asignado_id = int(asignado_id) if (asignado_id and asignado_id.strip()) else None

    if notas is not None and notas.strip():
        texto_nota = notas.strip()
        _archivar_notas_legacy_si_faltan(ticket)
        es_ajuste = (estado_anterior == "Requiere Ajustes") or any(
            c.tipo in ("solucion", "ajuste_realizado", "ajuste_solicitado", "entrega_cliente_devolucion")
            for c in ticket.comentarios
        )
        db.session.add(TicketComentario(
            ticket_id=ticket.id,
            autor_id=current_user.id,
            tipo="ajuste_realizado" if es_ajuste else "solucion",
            estado_resultante=ticket.estado,
            mensaje=texto_nota,
            fecha_creacion=obtener_hora_bogota(),
        ))
        ticket.notas_resolucion = texto_nota

    if ticket.local_id:
        db.session.add(BitacoraCliente(
            local_id=ticket.local_id,
            user_id=current_user.id,
            tipo="Ticket",
            titulo=f"Ticket #{ticket.id} pasó a «{ticket.estado}» por {current_user.nombre.split()[0]}",
            detalle=(notas.strip() if notas and notas.strip() else ticket.notas_resolucion) or f"Actualización en ticket ({ticket.titulo})."
        ))

    db.session.commit()
    if request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.accept_mimetypes.best == "application/json":
        return jsonify({
            "ok": True,
            "ticket_id": ticket.id,
            "estado": ticket.estado,
            "mensaje": f"Ticket #{ticket.id} actualizado a «{ticket.estado}»."
        })

    if ticket.estado == "Por Validar":
        dest = ticket.validador.nombre.split()[0] if ticket.validador else "Operaciones / Admin"
        flash(f"✅ Ticket #{ticket.id} marcado como solucionado y enviado a validación de {dest}.", "success")
    else:
        flash(f"✅ Ticket #{ticket.id} actualizado a «{ticket.estado}».", "success")

    next_url = request.form.get("next_url")
    if next_url:
        return redirect(next_url)
    return redirect(url_for("ti_bp.tickets"))


@ti_bp.route("/api/notificaciones", methods=["GET"])
@login_required
def api_notificaciones_tickets():
    """
    Endpoint JSON en tiempo real para notificaciones en PC, Android y iPhone (PWA/Navegador):
    - Asignados a Soporte ('Pendiente', 'En Desarrollo', 'Requiere Ajustes')
    - Por Validar (Operaciones / Admin validador)
    - Entrega al Cliente ('Pendiente Cliente')
    - Finalizados recientes (< 48h) para Operaciones, Admin y Soporte
    """
    asignados = TicketCambio.query.filter(
        TicketCambio.asignado_id == current_user.id,
        TicketCambio.estado.in_(["Pendiente", "En Desarrollo", "Requiere Ajustes"])
    ).order_by(TicketCambio.fecha_actualizacion.desc()).all()

    por_validar = TicketCambio.query.filter(
        TicketCambio.estado == "Por Validar",
        ((TicketCambio.validador_id == current_user.id) | ((TicketCambio.validador_id.is_(None)) & (TicketCambio.solicitante_id == current_user.id)))
    ).order_by(TicketCambio.fecha_actualizacion.desc()).all()

    entrega_cliente = TicketCambio.query.filter(
        TicketCambio.estado == "Pendiente Cliente",
        ((TicketCambio.responsable_entrega_id == current_user.id) | ((TicketCambio.responsable_entrega_id.is_(None)) & (TicketCambio.solicitante_id == current_user.id)))
    ).order_by(TicketCambio.fecha_actualizacion.desc()).all()

    limite_48h = obtener_hora_bogota() - timedelta(hours=48)
    finalizados_q = TicketCambio.query.filter(
        TicketCambio.estado == "Resuelto",
        TicketCambio.fecha_cierre >= limite_48h
    ).order_by(TicketCambio.fecha_cierre.desc()).all()

    if current_user.rol in ("admin", "operaciones_finanzas", "ti"):
        finalizados = finalizados_q[:5]
    else:
        finalizados = [
            tf for tf in finalizados_q
            if current_user.id in (tf.asignado_id, tf.solicitante_id, tf.validador_id, tf.responsable_entrega_id)
        ][:5]

    items = []
    for t in asignados:
        es_devolucion = bool(t.notas_validacion or t.notas_entrega_cliente or t.estado == "Requiere Ajustes")
        obs = t.notas_entrega_cliente or t.notas_validacion
        ts = (t.fecha_actualizacion or t.fecha_creacion).strftime("%Y-%m-%d %H:%M:%S")
        items.append({
            "key": f"asig_{t.id}_{t.estado}_{ts}",
            "id": t.id,
            "titulo": t.titulo,
            "estado": t.estado,
            "prioridad": t.prioridad,
            "tipo": "ajustes" if es_devolucion else "asignado",
            "encabezado": f"🔄 Ticket #{t.id} devuelto ({t.estado})" if (es_devolucion and obs) else f"🛠️ Ticket #{t.id} asignado ({t.estado})",
            "mensaje": (f"Novedad: {obs}" if (es_devolucion and obs) else t.titulo),
            "url": url_for("ti_bp.tickets", vista="mis_asignados")
        })

    for tv in por_validar:
        ts = (tv.fecha_actualizacion or tv.fecha_creacion).strftime("%Y-%m-%d %H:%M:%S")
        resp_nombre = tv.asignado.nombre.split()[0] if tv.asignado else "Soporte"
        items.append({
            "key": f"val_{tv.id}_{tv.estado}_{ts}",
            "id": tv.id,
            "titulo": tv.titulo,
            "estado": tv.estado,
            "prioridad": tv.prioridad,
            "tipo": "por_validar",
            "encabezado": f"✅ Ticket #{tv.id} listo para validar",
            "mensaje": f"{resp_nombre} reportó solución: {tv.notas_resolucion or tv.titulo}",
            "url": url_for("ti_bp.tickets", vista="por_validar")
        })

    for te in entrega_cliente:
        ts = (te.fecha_actualizacion or te.fecha_creacion).strftime("%Y-%m-%d %H:%M:%S")
        items.append({
            "key": f"ent_{te.id}_{te.estado}_{ts}",
            "id": te.id,
            "titulo": te.titulo,
            "estado": te.estado,
            "prioridad": te.prioridad,
            "tipo": "entrega_cliente",
            "encabezado": f"🤝 Ticket #{te.id} listo para presentar al cliente",
            "mensaje": te.notas_validacion or te.titulo,
            "url": url_for("ti_bp.tickets", vista="pendiente_cliente")
        })

    for tf in finalizados:
        ts = (tf.fecha_cierre or tf.fecha_actualizacion or tf.fecha_creacion).strftime("%Y-%m-%d %H:%M:%S")
        fecha_pres = tf.fecha_presentacion_cliente.strftime("%d/%m/%Y") if tf.fecha_presentacion_cliente else ""
        items.append({
            "key": f"fin_{tf.id}_{ts}",
            "id": tf.id,
            "titulo": tf.titulo,
            "estado": tf.estado,
            "prioridad": tf.prioridad,
            "tipo": "finalizado",
            "encabezado": f"🏁 Ticket #{tf.id} presentado y finalizado",
            "mensaje": f"Presentado el {fecha_pres}. {tf.titulo}" if fecha_pres else tf.titulo,
            "url": url_for("ti_bp.tickets", vista="cerrados")
        })

    return jsonify({
        "ok": True,
        "total": len(asignados) + len(por_validar) + len(entrega_cliente),
        "asignados_count": len(asignados),
        "por_validar_count": len(por_validar),
        "entrega_cliente_count": len(entrega_cliente),
        "finalizados_count": len(finalizados),
        "items": items
    })


@ti_bp.route("/tickets/<int:ticket_id>/validar", methods=["POST"])
@login_required
@tickets_access_required
def validar_ticket(ticket_id):
    """
    Etapa 2 — Validación de Quien Asignó el Ticket (Operaciones / Admin):
    - 'enviar_cliente' (o alias 'aprobar'): Marca 'Pendiente Cliente' y asigna la entrega
      únicamente a un usuario con rol Admin u Operaciones.
    - 'devolver_soporte' (o alias 'revisar'): Devuelve el ticket en estado 'Pendiente'
      al usuario de soporte que lo envió, guardando la novedad de devolución.
    """
    ticket = TicketCambio.query.get_or_404(ticket_id)
    if not (
        ticket.validador_id == current_user.id
        or ticket.solicitante_id == current_user.id
        or current_user.rol in ("admin", "operaciones_finanzas")
    ):
        abort(403)

    decision = request.form.get("decision", "enviar_cliente").strip()
    comentario = request.form.get("notas_validacion", "").strip()
    responsable_entrega_id = request.form.get("responsable_entrega_id", "").strip()

    _archivar_notas_legacy_si_faltan(ticket)

    if decision in ("enviar_cliente", "aprobar"):
        # Solo se puede enviar a presentar al cliente a Admin o Operaciones
        if responsable_entrega_id and responsable_entrega_id.isdigit():
            dest_user = db.session.get(User, int(responsable_entrega_id))
            if not dest_user or dest_user.rol not in ("admin", "operaciones_finanzas"):
                flash("La entrega al cliente solo puede asignarse a usuarios Admin u Operaciones.", "error")
                return redirect(url_for("ti_bp.tickets"))
            ticket.responsable_entrega_id = dest_user.id
        elif not ticket.responsable_entrega_id:
            if current_user.rol in ("admin", "operaciones_finanzas"):
                ticket.responsable_entrega_id = current_user.id
            elif ticket.solicitante and ticket.solicitante.rol in ("admin", "operaciones_finanzas"):
                ticket.responsable_entrega_id = ticket.solicitante.id
            else:
                fallback_ent = User.query.filter(User.rol.in_(["operaciones_finanzas", "admin"])).first()
                if fallback_ent:
                    ticket.responsable_entrega_id = fallback_ent.id

        ticket.estado = "Pendiente Cliente"
        ticket.validado_por_solicitante = True
        ticket.fecha_cierre = None
        texto_val = comentario or "Revisado conforme. Enviado para presentación y entrega al cliente."
        ticket.notas_validacion = texto_val
        tipo_val = "entrega_cliente_envio"
        dest_nombre = ticket.responsable_entrega.nombre.split()[0] if ticket.responsable_entrega else "Operaciones / Admin"
        msg_flash = f"🤝 Ticket #{ticket.id} revisado y enviado para entrega al cliente ({dest_nombre})."
        cat_flash = "success"
    else:
        # Devolver a soporte por novedades -> estado cambia a Pendiente para el responsable de soporte
        ticket.estado = "Pendiente"
        ticket.validado_por_solicitante = False
        ticket.fecha_cierre = None
        texto_val = comentario or "Devuelto a soporte por novedades para revisión."
        ticket.notas_validacion = texto_val
        tipo_val = "ajuste_solicitado"
        soporte_nombre = ticket.asignado.nombre.split()[0] if ticket.asignado else "Soporte"
        msg_flash = f"🔄 Ticket #{ticket.id} devuelto a Soporte ({soporte_nombre}) en estado Pendiente."
        cat_flash = "info"

    db.session.add(TicketComentario(
        ticket_id=ticket.id,
        autor_id=current_user.id,
        tipo=tipo_val,
        estado_resultante=ticket.estado,
        mensaje=texto_val,
        fecha_creacion=obtener_hora_bogota(),
    ))

    if ticket.local_id:
        db.session.add(BitacoraCliente(
            local_id=ticket.local_id,
            user_id=current_user.id,
            tipo="Ticket",
            titulo=f"Validación de Ticket #{ticket.id}: «{ticket.estado}»",
            detalle=f"Comentario de {current_user.nombre.split()[0]}: {ticket.notas_validacion}"
        ))

    db.session.commit()
    flash(msg_flash, cat_flash)

    next_url = request.form.get("next_url")
    if next_url:
        return redirect(next_url)
    return redirect(url_for("ti_bp.tickets"))


@ti_bp.route("/tickets/<int:ticket_id>/entrega-cliente", methods=["POST"])
@login_required
@tickets_access_required
def entrega_cliente(ticket_id):
    """
    Etapa 3 — Entrega y Presentación al Cliente (Operaciones / Admin):
    - Registra la fecha de presentación con el cliente.
    - 'finalizar': Única acción que marca el ticket como 'Resuelto' (Finalizado) y
      notifica a Operaciones, Admin y Soporte.
    - 'devolver_soporte': Si el cliente solicita un nuevo cambio, devuelve el ticket a Soporte
      en estado 'Pendiente' con la observación registrada.
    """
    ticket = TicketCambio.query.get_or_404(ticket_id)
    if not (
        current_user.rol in ("admin", "operaciones_finanzas")
        or ticket.responsable_entrega_id == current_user.id
    ):
        abort(403)

    accion = request.form.get("accion_entrega", "finalizar").strip()
    fecha_pres_str = request.form.get("fecha_presentacion_cliente", "").strip()
    comentario = request.form.get("notas_entrega_cliente", "").strip()

    _archivar_notas_legacy_si_faltan(ticket)

    if fecha_pres_str:
        try:
            ticket.fecha_presentacion_cliente = datetime.strptime(fecha_pres_str, "%Y-%m-%d").date()
        except ValueError:
            flash("Formato de fecha de presentación inválido.", "error")
            return redirect(url_for("ti_bp.tickets"))

    if accion == "finalizar":
        if not ticket.fecha_presentacion_cliente:
            ticket.fecha_presentacion_cliente = obtener_hora_bogota().date()
        ticket.estado = "Resuelto"
        ticket.fecha_cierre = obtener_hora_bogota()
        ticket.validado_por_solicitante = True
        fecha_fmt = ticket.fecha_presentacion_cliente.strftime("%d/%m/%Y")
        texto_ent = comentario or f"Presentado al cliente el {fecha_fmt} y dado por finalizado."
        ticket.notas_entrega_cliente = texto_ent
        db.session.add(TicketComentario(
            ticket_id=ticket.id,
            autor_id=current_user.id,
            tipo="finalizado_cliente",
            estado_resultante="Resuelto",
            mensaje=f"[Presentado el {fecha_fmt}] {texto_ent}",
            fecha_creacion=obtener_hora_bogota(),
        ))
        msg_flash = f"🏁 Ticket #{ticket.id} presentado al cliente y finalizado. Se notificó a Operaciones, Admin y Soporte."
        cat_flash = "success"
    else:
        ticket.estado = "Pendiente"
        ticket.fecha_cierre = None
        ticket.validado_por_solicitante = False
        fecha_info = f" [Revisión del {ticket.fecha_presentacion_cliente.strftime('%d/%m/%Y')}]" if ticket.fecha_presentacion_cliente else ""
        texto_ent = comentario or "Nuevo cambio solicitado en presentación con cliente. Devuelto a soporte."
        ticket.notas_entrega_cliente = texto_ent
        db.session.add(TicketComentario(
            ticket_id=ticket.id,
            autor_id=current_user.id,
            tipo="entrega_cliente_devolucion",
            estado_resultante="Pendiente",
            mensaje=f"{texto_ent}{fecha_info}",
            fecha_creacion=obtener_hora_bogota(),
        ))
        soporte_nombre = ticket.asignado.nombre.split()[0] if ticket.asignado else "Soporte"
        msg_flash = f"🔄 Ticket #{ticket.id} devuelto a Soporte ({soporte_nombre}) en estado Pendiente por cambios con cliente."
        cat_flash = "info"

    if ticket.local_id:
        db.session.add(BitacoraCliente(
            local_id=ticket.local_id,
            user_id=current_user.id,
            tipo="Ticket",
            titulo=f"Entrega al Cliente Ticket #{ticket.id}: «{ticket.estado}»",
            detalle=ticket.notas_entrega_cliente,
        ))

    db.session.commit()
    flash(msg_flash, cat_flash)

    next_url = request.form.get("next_url")
    if next_url:
        return redirect(next_url)
    return redirect(url_for("ti_bp.tickets"))


@ti_bp.route("/tickets/<int:ticket_id>/eliminar", methods=["POST"])
@login_required
@admin_required
def eliminar_ticket(ticket_id):
    """Eliminación definitiva de un ticket (restringido únicamente al rol admin)."""
    ticket = TicketCambio.query.get_or_404(ticket_id)
    id_ticket = ticket.id

    # Eliminar archivos adjuntos del servidor si existen
    upload_folder = current_app.config.get("TICKETS_UPLOAD_FOLDER")
    if upload_folder:
        for adj in ticket.adjuntos:
            ruta = adj.get("ruta")
            if ruta:
                archivo_path = os.path.join(upload_folder, ruta)
                if os.path.exists(archivo_path):
                    try:
                        os.remove(archivo_path)
                    except OSError:
                        pass

    db.session.delete(ticket)
    db.session.commit()

    flash(f"Ticket #{id_ticket} eliminado correctamente del sistema.", "success")
    return redirect(url_for("ti_bp.tickets"))


@ti_bp.route("/conexiones")
@login_required
@ti_required
def conexiones():
    """Centro de conexiones de sistemas: Uptime, URLs y acceso a servidores."""
    locales = Local.query.order_by(Local.nombre_marca).all()
    return render_template("ti/conexiones.html", locales=locales)
