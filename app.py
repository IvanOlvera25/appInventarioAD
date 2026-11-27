# app.py - Versión corregida para manejar migraciones
from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_file, send_from_directory, current_app
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from sqlalchemy import func  # <— lo usas en agregaciones
from sqlalchemy.orm import joinedload, selectinload  # <— eager loading
from flask_compress import Compress
from flask_caching import Cache
from datetime import datetime, timedelta, timezone, date
import sys
import pandas as pd
import os
import tempfile
import pymysql
import pymysql.cursors
from contextlib import contextmanager
from utils import now_mx, today_mx
from models import db, User, Project, Material, FabricRoll, Request, RequestItem, ProjectSummary, StockMovement, PurchaseRequest, VerificationCode, Department, Category, Unit, SystemAlert, AuditLog, SystemConfig, WarehouseLocation, Tool, ToolLoan, ToolRepair, ToolReservation, PurchaseStatus, ItemChangeRequest
from functools import wraps
import secrets  # <- si estás generando códigos de verificación
from sqlalchemy import text
from apscheduler.schedulers.background import BackgroundScheduler
import atexit
import hashlib
import threading
import time
from project_report import read_project_report, read_fp_availability

app = Flask(__name__)
app.config['SECRET_KEY'] = 'tu-clave-secreta-aqui'
# ===== BASE DE DATOS REMOTA PRINCIPAL =====
# AD17_DATABASE_URL permite apuntar a una base local para desarrollo. Sin esa
# variable se usa la de siempre, así que en el servidor nada cambia. El nombre
# lleva prefijo para no chocar con un DATABASE_URL del entorno.
app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get(
    'AD17_DATABASE_URL',
    'mysql+pymysql://IvanUriel:iuOp20!!25'
    '@ad17solutions.dscloud.me:3307/AD17_Almacen?charset=utf8mb4'
)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    'pool_pre_ping': True,
    'pool_recycle': 300,
    'pool_size': 5,           # conexiones permanentes en el pool
    'max_overflow': 10,        # conexiones adicionales temporales
    'pool_timeout': 30,        # espera máxima para obtener conexión
    'connect_args': {'connect_timeout': 10},
}
# ===== COMPRESIÓN GZIP/BROTLI =====
app.config['COMPRESS_ALGORITHM'] = ['br', 'gzip', 'deflate']
app.config['COMPRESS_MIN_SIZE'] = 500  # Comprimir respuestas > 500 bytes
# ===== CACHE EN MEMORIA =====
app.config['CACHE_TYPE'] = 'SimpleCache'
app.config['CACHE_DEFAULT_TIMEOUT'] = 60  # 60 segundos de cache por defecto

# Configuración para archivos
UPLOAD_FOLDER = 'uploads'
ALLOWED_EXTENSIONS = {'xlsx', 'xls', 'csv'}
ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
TOOL_PHOTOS_FOLDER = os.path.join(UPLOAD_FOLDER, 'herramientas')

# Departamentos de respaldo, para cuando el catálogo de la base está vacío.
# Son los que el formulario de alta ofrecía fijos en el HTML, así que coinciden
# con lo que la gente ha venido capturando. El catálogo editable vive en la
# tabla `department` y se administra en /admin/departments.
DEPARTMENTS_STATIC = [
    "Administración", "Costura", "Impresión",
    "Metal", "Montaje", "Stagging",
]

@app.context_processor
def inject_globals():
    try:
        active_depts = Department.query.filter_by(is_active=True).order_by(Department.name).all()
        departments = active_depts if active_depts else DEPARTMENTS_STATIC
    except Exception:
        departments = DEPARTMENTS_STATIC

    # Cargar categorías y unidades también
    try:
        categories = Category.query.filter_by(is_active=True).order_by(Category.name).all()
    except:
        categories = []
        
    try:
        units = Unit.query.filter_by(is_active=True).order_by(Unit.name).all()
    except:
        units = []

    # Cargar estado de los toggles del sistema
    try:
        stock_check_enabled = get_stock_check_enabled()
    except Exception:
        stock_check_enabled = False

    try:
        free_exit_enabled = get_free_exit_enabled()
    except Exception:
        free_exit_enabled = False

    return {
        'moment': datetime,
        'now': now_mx(),
        'departments': departments,
        'categories': categories,
        'units': units,
        'stock_check_enabled': stock_check_enabled,
        'free_exit_enabled': free_exit_enabled
    }

# Asegurarse de que el directorio existe
if not os.path.exists(UPLOAD_FOLDER):
    os.makedirs(UPLOAD_FOLDER)
if not os.path.exists(TOOL_PHOTOS_FOLDER):
    os.makedirs(TOOL_PHOTOS_FOLDER)

app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max file size

db.init_app(app)

# ===== MIGRACIÓN CRÍTICA: se ejecuta siempre (incluso en WSGI/PythonAnywhere) =====
with app.app_context():
    try:
        from sqlalchemy import text as _text, inspect as _inspect
        _inspector = _inspect(db.engine)
        if 'user' in _inspector.get_table_names():
            with db.engine.connect() as _conn:
                _col_len = _conn.execute(_text(
                    "SELECT CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user' AND COLUMN_NAME = 'password_hash'"
                )).scalar()
                if _col_len and int(_col_len) < 256:
                    _conn.execute(_text('ALTER TABLE `user` MODIFY COLUMN password_hash VARCHAR(256) NOT NULL'))
                    _conn.commit()
                    print("  ✅ Columna 'password_hash' ampliada a VARCHAR(256)")
    except Exception as _e:
        print(f"  ⚠️ Migración password_hash: {_e}")

# ===== MIGRACIONES CRÍTICAS TEMPRANAS =====
# Corren ANTES de cualquier request para garantizar que columnas/tablas existen.
with app.app_context():
    try:
        from sqlalchemy import text as _text2
        with db.engine.connect() as _conn2:

            # -- material.is_active --
            _has_is_active = _conn2.execute(_text2(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'material' AND COLUMN_NAME = 'is_active'"
            )).scalar()
            if not _has_is_active:
                _conn2.execute(_text2(
                    'ALTER TABLE `material` ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1'
                ))
                print("  ✅ Columna 'is_active' agregada a material")

            # -- material.disabled_at --
            _has_disabled_at = _conn2.execute(_text2(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'material' AND COLUMN_NAME = 'disabled_at'"
            )).scalar()
            if not _has_disabled_at:
                _conn2.execute(_text2(
                    'ALTER TABLE `material` ADD COLUMN disabled_at DATETIME DEFAULT NULL'
                ))
                print("  ✅ Columna 'disabled_at' agregada a material")

            # -- Tabla audit_log --
            _conn2.execute(_text2("""
                CREATE TABLE IF NOT EXISTS `audit_log` (
                    `id`         INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `table_name` VARCHAR(100) NOT NULL,
                    `record_id`  INT NOT NULL,
                    `action`     VARCHAR(20) NOT NULL,
                    `field_name` VARCHAR(100),
                    `old_value`  TEXT,
                    `new_value`  TEXT,
                    `changed_by` INT,
                    `changed_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    `ip_address` VARCHAR(45),
                    `notes`      TEXT,
                    INDEX idx_audit_table_record (`table_name`, `record_id`),
                    INDEX idx_audit_user (`changed_by`),
                    INDEX idx_audit_date (`changed_at`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            print("  ✅ Tabla 'audit_log' verificada/creada")

            # -- Tabla system_config --
            _conn2.execute(_text2("""
                CREATE TABLE IF NOT EXISTS `system_config` (
                    `id`         INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `key`        VARCHAR(100) NOT NULL UNIQUE,
                    `value`      VARCHAR(255) NOT NULL DEFAULT '0',
                    `updated_by` INT DEFAULT NULL,
                    `updated_at` DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            # Insertar valores default de system_config si no existen
            _conn2.execute(_text2("""
                INSERT IGNORE INTO `system_config` (`key`, `value`)
                VALUES ('stock_check_enabled', '0'),
                       ('free_exit_enabled', '0')
            """))
            print("  ✅ Tabla 'system_config' verificada/creada")

            # -- stock_movement.fabric_roll_id (rollo de origen de una salida de tela) --
            _has_roll_fk = _conn2.execute(_text2(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'stock_movement' AND COLUMN_NAME = 'fabric_roll_id'"
            )).scalar()
            if not _has_roll_fk:
                _conn2.execute(_text2('ALTER TABLE `stock_movement` ADD COLUMN fabric_roll_id INT DEFAULT NULL'))
                print("  ✅ Columna 'fabric_roll_id' agregada a stock_movement")
            # Backfill idempotente: cortes históricos ya guardaban reference_id = roll.id.
            # Solo toca filas de corte con fabric_roll_id aún vacío, así que tras la
            # primera vez no actualiza nada.
            _bf = _conn2.execute(_text2(
                "UPDATE `stock_movement` SET fabric_roll_id = reference_id "
                "WHERE reference_type = 'corte_rollo' AND fabric_roll_id IS NULL AND reference_id IS NOT NULL"
            ))
            if getattr(_bf, 'rowcount', 0):
                print(f"  ✅ Backfill fabric_roll_id en {_bf.rowcount} cortes históricos")

            # -- stock_movement.previous_stock (stock previo en ajustes manuales) --
            _has_prev_stock = _conn2.execute(_text2(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'stock_movement' AND COLUMN_NAME = 'previous_stock'"
            )).scalar()
            if not _has_prev_stock:
                _conn2.execute(_text2('ALTER TABLE `stock_movement` ADD COLUMN previous_stock FLOAT DEFAULT NULL'))
                print("  ✅ Columna 'previous_stock' agregada a stock_movement")

            # -- fabric_roll: created_at / created_by / finished_at (historial de rollos) --
            for _fr_col, _fr_ddl in (
                ('created_at',  'ALTER TABLE `fabric_roll` ADD COLUMN created_at DATETIME DEFAULT NULL'),
                ('created_by',  'ALTER TABLE `fabric_roll` ADD COLUMN created_by INT DEFAULT NULL'),
                ('finished_at', 'ALTER TABLE `fabric_roll` ADD COLUMN finished_at DATETIME DEFAULT NULL'),
            ):
                _fr_has = _conn2.execute(_text2(
                    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'fabric_roll' AND COLUMN_NAME = :c"
                ), {"c": _fr_col}).scalar()
                if not _fr_has:
                    _conn2.execute(_text2(_fr_ddl))
                    print(f"  ✅ Columna '{_fr_col}' agregada a fabric_roll")

            # -- Cortes de tela históricos: área real y ajustes mal tipificados --
            # Hasta octubre de 2026 el corte de rollo guardaba area='Producción'
            # por defecto en TODOS los motivos, y el motivo 'Ajuste de Inventario'
            # se registraba como salida. Ambas correcciones son deterministas: el
            # motivo real está en la nota del movimiento. Son idempotentes, así que
            # tras el primer arranque ya no actualizan nada.
            for _mot_label, _mot_area in (
                ('Muestra',             'Muestra'),
                ('Desperdicio',         'Desperdicio'),
                ('Material Defectuoso', 'Material Defectuoso'),
                ('Ajuste de Inventario', 'Ajuste de Inventario'),
            ):
                _fix_area = _conn2.execute(_text2(
                    "UPDATE `stock_movement` SET area = :area "
                    "WHERE reference_type = 'corte_rollo' AND area = 'Producción' "
                    "AND notes LIKE :pat"
                ), {"area": _mot_area, "pat": f"%Motivo: {_mot_label}%"})
                if getattr(_fix_area, 'rowcount', 0):
                    print(f"  ✅ Área corregida a '{_mot_area}' en {_fix_area.rowcount} corte(s) de tela")

            # Los cortes por ajuste de inventario dejan de contar como salida. Se
            # normaliza la cantidad a negativa, que es la convención de los ajustes.
            _fix_adj = _conn2.execute(_text2(
                "UPDATE `stock_movement` SET movement_type = 'ajuste', quantity = -ABS(quantity) "
                "WHERE reference_type = 'corte_rollo' AND movement_type = 'salida' "
                "AND notes LIKE '%Motivo: Ajuste de Inventario%'"
            ))
            if getattr(_fix_adj, 'rowcount', 0):
                print(f"  ✅ {_fix_adj.rowcount} corte(s) por ajuste reclasificados de salida a ajuste")

            # -- FP pendientes de asignar a cortes históricos --
            # Las FP de esos cortes solo las sabe producción, así que se capturan
            # en cortes_fp_asignaciones.py y se aplican en el siguiente arranque.
            # El candado por fp_code vacío lo hace idempotente y evita pisar una
            # FP ya registrada.
            try:
                from cortes_fp_asignaciones import pendientes as _fp_pendientes
                for _mv_id, _mv_fp in _fp_pendientes().items():
                    _fx = _conn2.execute(_text2(
                        "UPDATE `stock_movement` "
                        "SET fp_code = :fp, "
                        "    notes = CONCAT(COALESCE(notes, ''), ' · FP asignada posteriormente: ', :fp) "
                        "WHERE id = :id AND reference_type = 'corte_rollo' "
                        "AND (fp_code IS NULL OR fp_code = '')"
                    ), {"fp": _mv_fp, "id": _mv_id})
                    if getattr(_fx, 'rowcount', 0):
                        print(f"  ✅ Movimiento {_mv_id}: FP {_mv_fp} asignada")
            except ImportError:
                pass
            except Exception as _e_fp:
                print(f"  ⚠️  No se pudieron aplicar las FP pendientes: {_e_fp}")

            # -- Módulo de herramientas: tool / tool_reservation / tool_repair / tool_loan --
            # Sin FK a nivel de motor (igual que audit_log): las relaciones se resuelven
            # en SQLAlchemy y así el orden de creación nunca bloquea el arranque.
            _conn2.execute(_text2("""
                CREATE TABLE IF NOT EXISTS `tool` (
                    `id`               INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `code`             VARCHAR(50) NOT NULL UNIQUE,
                    `name`             VARCHAR(200) NOT NULL,
                    `serial_number`    VARCHAR(120) DEFAULT NULL,
                    `brand`            VARCHAR(120) DEFAULT NULL,
                    `model`            VARCHAR(120) DEFAULT NULL,
                    `tool_type`        VARCHAR(100) DEFAULT NULL,
                    `status`           VARCHAR(30) DEFAULT 'disponible',
                    `condition`        VARCHAR(30) DEFAULT 'bueno',
                    `cost`             FLOAT DEFAULT 0,
                    `acquisition_date` DATE DEFAULT NULL,
                    `photo`            VARCHAR(255) DEFAULT NULL,
                    `location`         VARCHAR(120) DEFAULT NULL,
                    `notes`            TEXT,
                    `is_active`        TINYINT(1) NOT NULL DEFAULT 1,
                    `created_at`       DATETIME DEFAULT CURRENT_TIMESTAMP,
                    `created_by`       INT DEFAULT NULL,
                    INDEX idx_tool_status (`status`),
                    INDEX idx_tool_serial (`serial_number`),
                    INDEX idx_tool_type (`tool_type`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))

            _conn2.execute(_text2("""
                CREATE TABLE IF NOT EXISTS `tool_reservation` (
                    `id`            INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `tool_id`       INT NOT NULL,
                    `area`          VARCHAR(120) NOT NULL,
                    `responsible`   VARCHAR(200) DEFAULT NULL,
                    `employee_id`   INT DEFAULT NULL,
                    `start_date`    DATE NOT NULL,
                    `end_date`      DATE NOT NULL,
                    `purpose`       TEXT,
                    `status`        VARCHAR(30) DEFAULT 'pendiente',
                    `notes`         TEXT,
                    `requested_by`  INT NOT NULL,
                    `created_at`    DATETIME DEFAULT CURRENT_TIMESTAMP,
                    `cancelled_at`  DATETIME DEFAULT NULL,
                    `cancel_reason` VARCHAR(255) DEFAULT NULL,
                    INDEX idx_resv_tool (`tool_id`),
                    INDEX idx_resv_status (`status`),
                    INDEX idx_resv_dates (`start_date`, `end_date`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))

            _conn2.execute(_text2("""
                CREATE TABLE IF NOT EXISTS `tool_repair` (
                    `id`          INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `tool_id`     INT NOT NULL,
                    `description` TEXT NOT NULL,
                    `provider`    VARCHAR(200) DEFAULT NULL,
                    `cost`        FLOAT DEFAULT 0,
                    `start_date`  DATE NOT NULL,
                    `end_date`    DATE DEFAULT NULL,
                    `status`      VARCHAR(30) DEFAULT 'en_proceso',
                    `notes`       TEXT,
                    `created_by`  INT DEFAULT NULL,
                    `created_at`  DATETIME DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_repair_tool (`tool_id`),
                    INDEX idx_repair_status (`status`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))

            _conn2.execute(_text2("""
                CREATE TABLE IF NOT EXISTS `tool_loan` (
                    `id`                   INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `tool_id`              INT NOT NULL,
                    `employee_id`          INT DEFAULT NULL,
                    `employee_name`        VARCHAR(200) NOT NULL,
                    `area`                 VARCHAR(120) DEFAULT NULL,
                    `fp_code`              VARCHAR(100) DEFAULT NULL,
                    `checkout_date`        DATETIME NOT NULL,
                    `expected_return_date` DATE DEFAULT NULL,
                    `actual_return_date`   DATETIME DEFAULT NULL,
                    `condition_on_return`  VARCHAR(30) DEFAULT NULL,
                    `delivered_by`         INT DEFAULT NULL,
                    `received_by`          INT DEFAULT NULL,
                    `reservation_id`       INT DEFAULT NULL,
                    `notes`                TEXT,
                    `return_notes`         TEXT,
                    `created_at`           DATETIME DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_loan_tool (`tool_id`),
                    INDEX idx_loan_open (`tool_id`, `actual_return_date`),
                    INDEX idx_loan_expected (`expected_return_date`),
                    INDEX idx_loan_reservation (`reservation_id`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            print("  ✅ Tablas del módulo de herramientas verificadas/creadas")

            _conn2.commit()
    except Exception as _e2:
        print(f"  ⚠️ Migraciones tempranas: {_e2}")


# ===== MIGRACIONES DE COMPRAS Y CAMBIOS A REQUISICIONES =====
# Van en su propio bloque a propósito: el de arriba es un único try, así que un
# fallo en cualquiera de sus sentencias saltaría todo lo que venga después. Al
# separarlas, estas corren aunque aquel falle, y viceversa.
with app.app_context():
    try:
        from sqlalchemy import text as _text3
        with db.engine.connect() as _conn3:
            # -- Catálogo de estados de compra (lo define el encargado de compras) --
            _conn3.execute(_text3("""
                CREATE TABLE IF NOT EXISTS `purchase_status` (
                    `id`         INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `name`       VARCHAR(80) NOT NULL UNIQUE,
                    `color`      VARCHAR(20) DEFAULT 'secondary',
                    `sort_order` INT DEFAULT 0,
                    `is_active`  TINYINT(1) NOT NULL DEFAULT 1,
                    `is_final`   TINYINT(1) NOT NULL DEFAULT 0,
                    `created_at` DATETIME DEFAULT CURRENT_TIMESTAMP
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            # Estados de arranque. Son solo un punto de partida: compras los edita
            # desde la interfaz. INSERT IGNORE evita repetirlos en cada reload.
            _conn3.execute(_text3("""
                INSERT IGNORE INTO `purchase_status` (`name`, `color`, `sort_order`, `is_final`)
                VALUES ('Pendiente',   'secondary', 10, 0),
                       ('Cotizando',   'info',      20, 0),
                       ('Autorizada',  'primary',   30, 0),
                       ('En tránsito', 'warning',   40, 0),
                       ('Recibida',    'success',   50, 1),
                       ('Cancelada',   'danger',    60, 1)
            """))
            print("  ✅ Catálogo 'purchase_status' verificado/creado")

            # -- Solicitudes de cancelación/intercambio de material --
            _conn3.execute(_text3("""
                CREATE TABLE IF NOT EXISTS `item_change_request` (
                    `id`              INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `request_item_id` INT NOT NULL,
                    `request_id`      INT NOT NULL,
                    `change_type`     VARCHAR(20) NOT NULL,
                    `new_material_id` INT DEFAULT NULL,
                    `new_quantity`    FLOAT DEFAULT NULL,
                    `reason`          TEXT,
                    `status`          VARCHAR(20) NOT NULL DEFAULT 'pendiente',
                    `requested_by`    INT NOT NULL,
                    `requested_at`    DATETIME DEFAULT CURRENT_TIMESTAMP,
                    `resolved_by`     INT DEFAULT NULL,
                    `resolved_at`     DATETIME DEFAULT NULL,
                    `response_notes`  TEXT,
                    INDEX idx_icr_item (`request_item_id`),
                    INDEX idx_icr_request (`request_id`),
                    INDEX idx_icr_status (`status`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """))
            print("  ✅ Tabla 'item_change_request' verificada/creada")

            # -- purchase_request: origen, fecha límite y estado --
            # Va aquí y no en safe_init_db() porque esa función solo corre por
            # CLI: bajo WSGI nunca se ejecuta y las columnas no se agregaban.
            for _pr_col, _pr_ddl in (
                ('request_id',      'ALTER TABLE `purchase_request` ADD COLUMN request_id INT DEFAULT NULL'),
                ('request_item_id', 'ALTER TABLE `purchase_request` ADD COLUMN request_item_id INT DEFAULT NULL'),
                ('deadline',        'ALTER TABLE `purchase_request` ADD COLUMN deadline DATE DEFAULT NULL'),
                ('status_id',       'ALTER TABLE `purchase_request` ADD COLUMN status_id INT DEFAULT NULL'),
                ('updated_at',      'ALTER TABLE `purchase_request` ADD COLUMN updated_at DATETIME DEFAULT NULL'),
            ):
                _pr_has = _conn3.execute(_text3(
                    "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'purchase_request' "
                    "AND COLUMN_NAME = :c"
                ), {"c": _pr_col}).scalar()
                if not _pr_has:
                    _conn3.execute(_text3(_pr_ddl))
                    print(f"  ✅ Columna '{_pr_col}' agregada a purchase_request")

            # -- Migrar quantity_to_purchase → purchase_request --
            # Las compras pendientes vivían como un número suelto en el renglón de la
            # requisición, sin fecha límite ni estado. Se convierten en filas de
            # purchase_request. El NOT EXISTS lo hace idempotente.
            _mig_pr = _conn3.execute(_text3("""
                INSERT INTO `purchase_request`
                    (request_number, material_id, quantity, requested_by, status,
                     request_id, request_item_id, deadline, status_id, created_at, notes)
                SELECT CONCAT('CMP-', LPAD(ri.id, 6, '0')),
                       ri.material_id,
                       ROUND(ri.quantity_to_purchase, 4),
                       r.user_id,
                       'pendiente',
                       r.id,
                       ri.id,
                       r.acquisition_deadline,
                       (SELECT id FROM `purchase_status` WHERE name = 'Pendiente' LIMIT 1),
                       COALESCE(r.created_at, NOW()),
                       'Migrada desde request_item.quantity_to_purchase'
                FROM `request_item` ri
                JOIN `request` r ON r.id = ri.request_id
                WHERE ri.quantity_to_purchase > 0
                  AND ri.material_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM `purchase_request` pr WHERE pr.request_item_id = ri.id
                  )
            """))
            if getattr(_mig_pr, 'rowcount', 0):
                print(f"  ✅ {_mig_pr.rowcount} compra(s) migradas de request_item a purchase_request")

            _conn3.commit()
    except Exception as _e3:
        print(f"  ⚠️ Migraciones de compras: {_e3}")


# ===== CATÁLOGO DE DEPARTAMENTOS =====
# Bloque propio: sembrar departamentos no tiene nada que ver con las compras, y
# compartir un try haría que un fallo en aquellas se llevara esto por delante.
with app.app_context():
    try:
        from sqlalchemy import text as _text4
        with db.engine.connect() as _conn4:
            # -- user.area: el Jefe de Área solo ve lo de su área --
            _has_area = _conn4.execute(_text4(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user' AND COLUMN_NAME = 'area'"
            )).scalar()
            if not _has_area:
                _conn4.execute(_text4('ALTER TABLE `user` ADD COLUMN area VARCHAR(120) DEFAULT NULL'))
                print("  ✅ Columna 'area' agregada a user")

            # -- stock_movement.requester: separar solicitante de usuario --
            _has_req = _conn4.execute(_text4(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'stock_movement' "
                "AND COLUMN_NAME = 'requester'"
            )).scalar()
            if not _has_req:
                _conn4.execute(_text4(
                    'ALTER TABLE `stock_movement` ADD COLUMN requester VARCHAR(150) DEFAULT NULL'))
                print("  ✅ Columna 'requester' agregada a stock_movement")

            # Rescatar el solicitante que quedó dentro de las notas. Idempotente:
            # solo toca filas con requester vacío.
            _bf_req = _conn4.execute(_text4(
                "UPDATE `stock_movement` "
                "SET requester = NULLIF(TRIM(SUBSTRING_INDEX("
                "        SUBSTRING_INDEX(notes, 'Solicitante:', -1), '.', 1)), '') "
                "WHERE (requester IS NULL OR requester = '') "
                "  AND notes LIKE '%Solicitante:%'"
            ))
            if getattr(_bf_req, 'rowcount', 0):
                print(f"  ✅ Solicitante rescatado de las notas en {_bf_req.rowcount} movimiento(s)")

            # -- Catálogo de departamentos --
            # Alta y edición de requisiciones ofrecían listas distintas: una fija
            # en el HTML y otra estática en el código. Ahora ambas leen la tabla
            # `department`, así que si está vacía se siembra con lo que de verdad
            # se ha capturado, para que nadie pierda una opción que ya usaba.
            _tiene_depto = _conn4.execute(_text4(
                "SELECT COUNT(*) FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'department'"
            )).scalar()
            if _tiene_depto:
                _depto_vacio = _conn4.execute(_text4('SELECT COUNT(*) FROM `department`')).scalar() == 0
                if _depto_vacio:
                    # Lo ya capturado en requisiciones manda sobre cualquier lista.
                    _usados = [r[0] for r in _conn4.execute(_text4(
                        "SELECT DISTINCT TRIM(department) FROM `request` "
                        "WHERE department IS NOT NULL AND TRIM(department) <> ''"
                    )).fetchall()]
                    _nombres, _vistos = [], set()
                    for _n in list(_usados) + DEPARTMENTS_STATIC:
                        _clave = _n.strip().casefold()
                        if _clave and _clave not in _vistos:
                            _vistos.add(_clave)
                            _nombres.append(_n.strip())
                    for _n in _nombres:
                        _conn4.execute(_text4(
                            'INSERT IGNORE INTO `department` (name, is_active, created_at) '
                            'VALUES (:n, 1, NOW())'
                        ), {"n": _n})
                    if _nombres:
                        print(f"  ✅ Catálogo de departamentos sembrado: {', '.join(_nombres)}")

            _conn4.commit()
    except Exception as _e4:
        print(f"  ⚠️ Catálogo de departamentos: {_e4}")
# ===== FIN MIGRACIONES CRÍTICAS TEMPRANAS =====

Compress(app)   # Compresión automática de respuestas HTML/JSON
cache = Cache(app)  # Cache en memoria
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def get_stock_check_enabled():
    """Retorna True si la validación de stock suficiente está habilitada.
    Cuando es False, se permiten salidas aunque el stock quede negativo.
    Por defecto retorna False (desactivado) para que la app sea usable antes
    de terminar el conteo físico.
    """
    try:
        cfg = SystemConfig.query.filter_by(key='stock_check_enabled').first()
        return cfg is not None and cfg.value == '1'
    except Exception:
        return False  # Fallback seguro si la tabla aún no existe


def get_free_exit_enabled():
    """Retorna True si las salidas libres (sin FP ni requisición) están habilitadas.
    Permite a almacenistas registrar salidas directamente del inventario sin
    necesidad de crear una requisición previa.
    """
    try:
        cfg = SystemConfig.query.filter_by(key='free_exit_enabled').first()
        return cfg is not None and cfg.value == '1'
    except Exception:
        return False




@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

@app.context_processor
def inject_datetime():
    return {
        'moment': datetime,
        'now': now_mx()
    }

# Función para verificar si la base de datos necesita migración
# Reemplaza estas funciones en tu app.py

def check_database_migration_needed():
    """Verifica si la base de datos necesita migración"""
    try:
        # Primero verificar si las tablas existen
        db.create_all()

        # ===== MIGRACIÓN AUTOMÁTICA DE COLUMNAS REQUEST =====
        from sqlalchemy import text, inspect
        inspector = inspect(db.engine)

        if 'request' in inspector.get_table_names():
            columns = [col['name'] for col in inspector.get_columns('request')]

            with db.engine.connect() as conn:
                if 'acquisition_deadline' not in columns:
                    conn.execute(text('ALTER TABLE request ADD COLUMN acquisition_deadline DATE'))
                    print("  ✅ Columna 'acquisition_deadline' agregada")
                if 'production_start_date' not in columns:
                    conn.execute(text('ALTER TABLE request ADD COLUMN production_start_date DATE'))
                    print("  ✅ Columna 'production_start_date' agregada")
                if 'has_returns' not in columns:
                    conn.execute(text('ALTER TABLE request ADD COLUMN has_returns BOOLEAN DEFAULT 0'))
                    print("  ✅ Columna 'has_returns' agregada")
                conn.commit()
        # ===== FIN MIGRACIÓN REQUEST =====

        # ===== MIGRACIÓN AUTOMÁTICA DE COLUMNAS PROJECT =====
        if 'project' in inspector.get_table_names():
            columns = [col['name'] for col in inspector.get_columns('project')]

            with db.engine.connect() as conn:
                if 'client' not in columns:
                    conn.execute(text('ALTER TABLE project ADD COLUMN client VARCHAR(150)'))
                    print("  ✅ Columna 'client' agregada a project")
                conn.commit()
        # ===== FIN MIGRACIÓN PROJECT =====

        # ===== MIGRACIÓN AUTOMÁTICA DE COLUMNAS MATERIAL =====
        if 'material' in inspector.get_table_names():
            columns = [col['name'] for col in inspector.get_columns('material')]

            with db.engine.connect() as conn:
                if 'fabric_width' not in columns:
                    conn.execute(text('ALTER TABLE material ADD COLUMN fabric_width FLOAT'))
                    print("  ✅ Columna 'fabric_width' agregada a material")
                if 'is_recycled' not in columns:
                    conn.execute(text('ALTER TABLE material ADD COLUMN is_recycled BOOLEAN DEFAULT 0'))
                    print("  ✅ Columna 'is_recycled' agregada a material")
                if 'is_pre_recycled' not in columns:
                    conn.execute(text('ALTER TABLE material ADD COLUMN is_pre_recycled BOOLEAN DEFAULT 0'))
                    print("  ✅ Columna 'is_pre_recycled' agregada a material")
                if 'recycled_from_id' not in columns:
                    conn.execute(text('ALTER TABLE material ADD COLUMN recycled_from_id INTEGER'))
                    print("  ✅ Columna 'recycled_from_id' agregada a material")
                if 'category_id' not in columns:
                    conn.execute(text('ALTER TABLE material ADD COLUMN category_id INTEGER'))
                    print("  ✅ Columna 'category_id' agregada a material")
                if 'unit_id' not in columns:
                    conn.execute(text('ALTER TABLE material ADD COLUMN unit_id INTEGER'))
                    print("  ✅ Columna 'unit_id' agregada a material")
                conn.commit()
        # ===== FIN MIGRACIÓN MATERIAL =====

        # Verificar columnas requeridas en stock_movement (MySQL-compatible)
        try:
            result = db.session.execute(db.text(
                "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                "WHERE TABLE_SCHEMA = 'AD17_Almacen' AND TABLE_NAME = 'stock_movement'"
            )).fetchall()
            column_names = [row[0] for row in result]
            required_columns = ['idm', 'rollos', 'fp_code', 'fecha', 'hora', 'personal', 'area', 'updated_at']
            missing_columns = [col for col in required_columns if col not in column_names]
            if missing_columns:
                print(f"⚠️  Columnas faltantes en stock_movement: {', '.join(missing_columns)}")
                return True
        except Exception:
            pass  # Si la tabla no existe aún, db.create_all() la creará

        return False  # No necesita migración

    except Exception as e:
        print(f"⚠️  Error al verificar migración: {e}")
        return False  # En MySQL continuar de todas formas

def _mysql_column_exists(conn, table, column, schema='AD17_Almacen'):
    """Verifica si una columna existe en MySQL usando INFORMATION_SCHEMA"""
    result = conn.execute(text(
        "SELECT COUNT(*) FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA = :schema AND TABLE_NAME = :table AND COLUMN_NAME = :column"
    ), {"schema": schema, "table": table, "column": column}).scalar()
    return result > 0

def safe_init_db():
    """Inicializa la base de datos de forma segura con MySQL"""
    try:
        # Crear todas las tablas que no existan
        db.create_all()

        from sqlalchemy import text, inspect
        inspector = inspect(db.engine)
        tables = inspector.get_table_names()

        # ===== MIGRACIÓN AUTOMÁTICA DE COLUMNAS (MySQL-safe) =====
        with db.engine.connect() as conn:

            if 'request' in tables:
                if not _mysql_column_exists(conn, 'request', 'acquisition_deadline'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN acquisition_deadline DATE'))
                    print("  ✅ Columna 'acquisition_deadline' agregada")
                if not _mysql_column_exists(conn, 'request', 'production_start_date'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN production_start_date DATE'))
                    print("  ✅ Columna 'production_start_date' agregada")
                if not _mysql_column_exists(conn, 'request', 'assembly_start_date'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN assembly_start_date DATE'))
                    print("  ✅ Columna 'assembly_start_date' agregada")
                if not _mysql_column_exists(conn, 'request', 'assembly_end_date'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN assembly_end_date DATE'))
                    print("  ✅ Columna 'assembly_end_date' agregada")
                if not _mysql_column_exists(conn, 'request', 'has_returns'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN has_returns TINYINT(1) DEFAULT 0'))
                    print("  ✅ Columna 'has_returns' agregada")
                if not _mysql_column_exists(conn, 'request', 'cancellation_requested'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN cancellation_requested TINYINT(1) DEFAULT 0'))
                    print("  ✅ Columna 'cancellation_requested' agregada")
                if not _mysql_column_exists(conn, 'request', 'cancellation_requested_by'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN cancellation_requested_by INT'))
                    print("  ✅ Columna 'cancellation_requested_by' agregada")
                if not _mysql_column_exists(conn, 'request', 'cancellation_requested_at'):
                    conn.execute(text('ALTER TABLE `request` ADD COLUMN cancellation_requested_at DATETIME'))
                    print("  ✅ Columna 'cancellation_requested_at' agregada")

            if 'project' in tables:
                if not _mysql_column_exists(conn, 'project', 'client'):
                    conn.execute(text('ALTER TABLE `project` ADD COLUMN client VARCHAR(150)'))
                    print("  ✅ Columna 'client' agregada a project")
                if not _mysql_column_exists(conn, 'project', 'analysis_date'):
                    conn.execute(text('ALTER TABLE `project` ADD COLUMN analysis_date DATE'))
                    print("  ✅ Columna 'analysis_date' agregada a project")

            if 'material' in tables:
                if not _mysql_column_exists(conn, 'material', 'fabric_width'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN fabric_width FLOAT'))
                    print("  ✅ Columna 'fabric_width' agregada a material")
                if not _mysql_column_exists(conn, 'material', 'is_recycled'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN is_recycled TINYINT(1) DEFAULT 0'))
                    print("  ✅ Columna 'is_recycled' agregada a material")
                if not _mysql_column_exists(conn, 'material', 'is_pre_recycled'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN is_pre_recycled TINYINT(1) DEFAULT 0'))
                    print("  ✅ Columna 'is_pre_recycled' agregada a material")
                if not _mysql_column_exists(conn, 'material', 'recycled_from_id'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN recycled_from_id INT'))
                    print("  ✅ Columna 'recycled_from_id' agregada a material")
                if not _mysql_column_exists(conn, 'material', 'category_id'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN category_id INT'))
                    print("  ✅ Columna 'category_id' agregada a material")
                if not _mysql_column_exists(conn, 'material', 'unit_id'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN unit_id INT'))
                    print("  ✅ Columna 'unit_id' agregada a material")

            if 'stock_movement' in tables:
                if not _mysql_column_exists(conn, 'stock_movement', 'idm'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN idm VARCHAR(50)'))
                    print("  ✅ Columna 'idm' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'rollos'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN rollos INT DEFAULT 0'))
                    print("  ✅ Columna 'rollos' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'personal'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN personal VARCHAR(100)'))
                    print("  ✅ Columna 'personal' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'area'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN area VARCHAR(100)'))
                    print("  ✅ Columna 'area' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'fp_code'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN fp_code VARCHAR(100)'))
                    print("  ✅ Columna 'fp_code' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'fecha'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN fecha DATE'))
                    print("  ✅ Columna 'fecha' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'hora'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN hora TIME'))
                    print("  ✅ Columna 'hora' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'updated_at'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN updated_at DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP'))
                    print("  ✅ Columna 'updated_at' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'fabric_roll_id'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN fabric_roll_id INT DEFAULT NULL'))
                    print("  ✅ Columna 'fabric_roll_id' agregada a stock_movement")
                if not _mysql_column_exists(conn, 'stock_movement', 'previous_stock'):
                    conn.execute(text('ALTER TABLE `stock_movement` ADD COLUMN previous_stock FLOAT DEFAULT NULL'))
                    print("  ✅ Columna 'previous_stock' agregada a stock_movement")

            if 'fabric_roll' in tables:
                if not _mysql_column_exists(conn, 'fabric_roll', 'created_at'):
                    conn.execute(text('ALTER TABLE `fabric_roll` ADD COLUMN created_at DATETIME DEFAULT NULL'))
                    print("  ✅ Columna 'created_at' agregada a fabric_roll")
                if not _mysql_column_exists(conn, 'fabric_roll', 'created_by'):
                    conn.execute(text('ALTER TABLE `fabric_roll` ADD COLUMN created_by INT DEFAULT NULL'))
                    print("  ✅ Columna 'created_by' agregada a fabric_roll")
                if not _mysql_column_exists(conn, 'fabric_roll', 'finished_at'):
                    conn.execute(text('ALTER TABLE `fabric_roll` ADD COLUMN finished_at DATETIME DEFAULT NULL'))
                    print("  ✅ Columna 'finished_at' agregada a fabric_roll")

            if 'request_item' in tables:
                if not _mysql_column_exists(conn, 'request_item', 'item_status'):
                    conn.execute(text("ALTER TABLE `request_item` ADD COLUMN item_status VARCHAR(50) DEFAULT 'pendiente'"))
                    print("  ✅ Columna 'item_status' agregada a request_item")
                if not _mysql_column_exists(conn, 'request_item', 'quantity_to_purchase'):
                    conn.execute(text('ALTER TABLE `request_item` ADD COLUMN quantity_to_purchase FLOAT DEFAULT 0'))
                    print("  ✅ Columna 'quantity_to_purchase' agregada a request_item")
                if not _mysql_column_exists(conn, 'request_item', 'quantity_supplied'):
                    conn.execute(text('ALTER TABLE `request_item` ADD COLUMN quantity_supplied FLOAT DEFAULT 0'))
                    print("  ✅ Columna 'quantity_supplied' agregada a request_item")
                if not _mysql_column_exists(conn, 'request_item', 'item_notes'):
                    conn.execute(text('ALTER TABLE `request_item` ADD COLUMN item_notes TEXT'))
                    print("  ✅ Columna 'item_notes' agregada a request_item")
                if not _mysql_column_exists(conn, 'request_item', 'actual_return_date'):
                    conn.execute(text('ALTER TABLE `request_item` ADD COLUMN actual_return_date DATE'))
                    print("  ✅ Columna 'actual_return_date' agregada a request_item")

            if 'user' in tables:
                if not _mysql_column_exists(conn, 'user', 'is_verified'):
                    conn.execute(text('ALTER TABLE `user` ADD COLUMN is_verified TINYINT(1) DEFAULT 0'))
                    print("  ✅ Columna 'is_verified' agregada a user")
                if not _mysql_column_exists(conn, 'user', 'verified_at'):
                    conn.execute(text('ALTER TABLE `user` ADD COLUMN verified_at DATETIME'))
                    print("  ✅ Columna 'verified_at' agregada a user")
                if not _mysql_column_exists(conn, 'user', 'is_leader'):
                    conn.execute(text('ALTER TABLE `user` ADD COLUMN is_leader TINYINT(1) DEFAULT 0'))
                    print("  ✅ Columna 'is_leader' agregada a user")
                # Ampliar password_hash si es muy corta para hashes scrypt
                col_info = conn.execute(text(
                    "SELECT CHARACTER_MAXIMUM_LENGTH FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = 'AD17_Almacen' AND TABLE_NAME = 'user' AND COLUMN_NAME = 'password_hash'"
                )).scalar()
                if col_info and int(col_info) < 256:
                    conn.execute(text('ALTER TABLE `user` MODIFY COLUMN password_hash VARCHAR(256) NOT NULL'))
                    print("  ✅ Columna 'password_hash' ampliada a VARCHAR(256)")
                # Asociación con empleados de AD17_RH
                if not _mysql_column_exists(conn, 'user', 'employee_id'):
                    conn.execute(text('ALTER TABLE `user` ADD COLUMN employee_id INT DEFAULT NULL'))
                    print("  ✅ Columna 'employee_id' agregada a user")
                if not _mysql_column_exists(conn, 'user', 'employee_name'):
                    conn.execute(text('ALTER TABLE `user` ADD COLUMN employee_name VARCHAR(200) DEFAULT NULL'))
                    print("  ✅ Columna 'employee_name' agregada a user")

            if 'material' in tables:
                if not _mysql_column_exists(conn, 'material', 'is_active'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN is_active TINYINT(1) NOT NULL DEFAULT 1'))
                    print("  ✅ Columna 'is_active' agregada a material")
                if not _mysql_column_exists(conn, 'material', 'disabled_at'):
                    conn.execute(text('ALTER TABLE `material` ADD COLUMN disabled_at DATETIME DEFAULT NULL'))
                    print("  ✅ Columna 'disabled_at' agregada a material")


            # ===== CREAR TABLA audit_log SI NO EXISTE =====
            conn.execute(text("""
                CREATE TABLE IF NOT EXISTS `audit_log` (
                    `id`         INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                    `table_name` VARCHAR(100) NOT NULL,
                    `record_id`  INT NOT NULL,
                    `action`     VARCHAR(20) NOT NULL,
                    `field_name` VARCHAR(100),
                    `old_value`  TEXT,
                    `new_value`  TEXT,
                    `changed_by` INT,
                    `changed_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    `ip_address` VARCHAR(45),
                    `notes`      TEXT,
                    INDEX idx_audit_table_record (`table_name`, `record_id`),
                    INDEX idx_audit_user (`changed_by`),
                    INDEX idx_audit_date (`changed_at`)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """))
            print("  ✅ Tabla 'audit_log' verificada/creada")
            # ===== FIN audit_log =====

            conn.commit()

        # ===== FIN MIGRACIÓN AUTOMÁTICA =====

        print("✅ Base de datos remota verificada correctamente")
        return True

    except Exception as e:
        print(f"❌ Error al inicializar base de datos: {e}")
        import traceback
        traceback.print_exc()
        return False


def create_system_alert(alert_type, message, severity='info', target_user_id=None, request_id=None):
    """Helper para crear alertas del sistema persistentes.
    Si target_user_id es None, la alerta es visible para todos los usuarios.
    """
    try:
        alert = SystemAlert(
            alert_type=alert_type,
            message=message,
            severity=severity,
            target_user_id=target_user_id,
            request_id=request_id,
            created_at=now_mx()
        )
        db.session.add(alert)
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"⚠️ Error creando alerta del sistema: {e}")


def notify_leaders(department, alert_type, message, severity='info', request_id=None):
    """Envia una alerta a todos los lideres del departamento dado.
    Si department es None o no hay lideres, no hace nada.
    Se invoca ADEMAS de create_system_alert para el autor de la req.
    """
    try:
        leaders = User.query.filter(
            User.is_leader == True,
            User.department == department
        ).all()
        for leader in leaders:
            alert = SystemAlert(
                alert_type=alert_type,
                message=message,
                severity=severity,
                target_user_id=leader.id,
                request_id=request_id,
                created_at=now_mx()
            )
            db.session.add(alert)
        if leaders:
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"⚠️ Error notificando lideres [{department}]: {e}")


def log_change(table_name, record_id, action, changed_fields=None, notes=None):
    """Registra cambios en audit_log (append-only, nunca se edita).

    Args:
        table_name:     Nombre de la tabla afectada ('request', 'material', etc.)
        record_id:      ID del registro modificado.
        action:         'CREATE' | 'UPDATE' | 'DELETE'
        changed_fields: dict { field_name: (old_value, new_value) }
                        Solo para action='UPDATE'. Se omiten campos donde
                        old_value == new_value.
        notes:          Texto libre de contexto (ej: número de requisición).
    """
    try:
        user_id = current_user.id if current_user and current_user.is_authenticated else None
        try:
            ip = request.remote_addr
        except RuntimeError:
            ip = None

        if action in ('CREATE', 'DELETE') or not changed_fields:
            entry = AuditLog(
                table_name=table_name,
                record_id=record_id,
                action=action,
                changed_by=user_id,
                ip_address=ip,
                notes=notes
            )
            db.session.add(entry)
        else:
            any_added = False
            for field, values in changed_fields.items():
                old_val, new_val = values
                # Solo registrar si el valor realmente cambió
                if str(old_val if old_val is not None else '') != str(new_val if new_val is not None else ''):
                    entry = AuditLog(
                        table_name=table_name,
                        record_id=record_id,
                        action='UPDATE',
                        field_name=field,
                        old_value=str(old_val) if old_val is not None else None,
                        new_value=str(new_val) if new_val is not None else None,
                        changed_by=user_id,
                        ip_address=ip,
                        notes=notes
                    )
                    db.session.add(entry)
                    any_added = True
            # Si ningún campo cambió, no escribir nada
            if not any_added:
                return

        # Flush sin commit: el commit lo hará el endpoint principal
        db.session.flush()

    except Exception as e:
        app.logger.error(f"⚠️ Error registrando audit_log [{table_name}#{record_id}]: {e}")


class RemoteDatabase:
    """Clase para manejar la conexión a la base de datos MySQL remota"""
    def __init__(self):
        self.connection_params = {
            "host": "ad17solutions.dscloud.me",
            "port": 3307,
            "user": "IvanUriel",
            "password": "iuOp20!!25",
            "charset": 'utf8mb4',
            "cursorclass": pymysql.cursors.DictCursor,
            "connect_timeout": 10,   # máx 10s para establecer conexión
            "read_timeout": 15,      # máx 15s esperando datos
            "write_timeout": 10,     # máx 10s escribiendo datos
        }

    @contextmanager
    def get_connection(self, database="AD17_Materiales", retries=2):
        """Context manager para conexiones a la base de datos con reintentos"""
        import time
        connection = None
        last_error = None

        for attempt in range(1, retries + 1):
            try:
                params = self.connection_params.copy()
                params['database'] = database
                connection = pymysql.connect(**params)
                yield connection
                return  # éxito, salir
            except (pymysql.err.OperationalError, pymysql.err.InterfaceError, OSError) as e:
                last_error = e
                err_code = e.args[0] if e.args else 0
                # Códigos recuperables: 2003=Can't connect, 2006=Server gone, 2013=Lost connection
                if err_code in (2003, 2006, 2013) or isinstance(e, (OSError, TimeoutError)):
                    app.logger.warning(
                        f"⚠️ Conexión remota falló (intento {attempt}/{retries}): {e}"
                    )
                    if connection:
                        try:
                            connection.close()
                        except Exception:
                            pass
                        connection = None
                    if attempt < retries:
                        time.sleep(1)  # esperar 1s antes de reintentar
                        continue
                # Error no recuperable, propagar
                if connection:
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                raise
            except pymysql.Error as e:
                app.logger.error(f"Error de conexión MySQL: {e}")
                if connection:
                    try:
                        connection.rollback()
                    except Exception:
                        pass
                raise
            finally:
                if connection:
                    try:
                        connection.close()
                    except Exception:
                        pass
                    connection = None

        # Si agotamos reintentos
        if last_error:
            app.logger.error(f"❌ Conexión remota agotó {retries} reintentos: {last_error}")
            raise last_error

    def get_empleados_activos(self):
            """Obtener lista de empleados activos ordenados alfabéticamente"""
            query = """
            SELECT id, nomPropio as nombre
            FROM AD17_RH.empleados_activos
            ORDER BY nomPropio ASC;
            """
            try:
                with self.get_connection(database="AD17_RH") as conn:
                    with conn.cursor() as cursor:
                        cursor.execute(query)
                        rows = cursor.fetchall()
                        # Normalizar datos
                        for r in rows:
                            r['id'] = int(r['id']) if r.get('id') is not None else None
                            r['nombre'] = (r.get('nombre') or '').strip()
                        return rows
            except Exception as e:
                app.logger.error(f"Error obteniendo empleados activos: {e}")
                return []

    def get_empleado_by_id(self, employee_id):
        """Obtener información de un empleado por su ID"""
        query = """
        SELECT id, nomPropio as nombre
        FROM AD17_RH.empleados_activos
        WHERE id = %s;
        """
        try:
            with self.get_connection(database="AD17_RH") as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query, (employee_id,))
                    row = cursor.fetchone()
                    if row:
                        row['nombre'] = (row.get('nombre') or '').strip()
                    return row
        except Exception as e:
            app.logger.error(f"Error obteniendo empleado {employee_id}: {e}")
            return None

    def get_materiales_habilitados(self):
        """Obtener materiales habilitados con categorías y unidades correctas"""
        query = """
        SELECT i.id,
               d.nombre AS material,
               u.unidad AS uni_simbolo,
               u.singular AS uni_singular,
               u.plural AS uni_plural,
               u.tipovar AS tipovar,
               c.categoria AS categoria,
               d.descripcion AS descripcion,
               i.timestamp AS alta,
               d.timestamp AS modificacion
        FROM AD17_Materiales.ID AS i
        LEFT JOIN (
            SELECT * FROM AD17_Materiales.Datos
            WHERE regID IN (
                SELECT MAX(regID)
                FROM AD17_Materiales.Datos
                GROUP BY matID
            )
        ) AS d ON d.matID = i.id
        LEFT JOIN AD17_Materiales.Categoria AS c ON c.regID = d.categoria
        LEFT JOIN AD17_General.Unidades AS u ON u.regID = d.unidad
        WHERE i.habilitado = true
        ORDER BY material ASC;
        """
        try:
            with self.get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query)
                    rows = cursor.fetchall()

                    # Normalización y logging mejorado
                    for r in rows:
                        r['id'] = str(r['id']).strip() if r.get('id') is not None else None
                        r['material'] = (r.get('material') or '').strip()
                        r['categoria'] = (r.get('categoria') or '').strip()
                        r['descripcion'] = (r.get('descripcion') or '').strip()
                        r['uni_simbolo'] = (r.get('uni_simbolo') or '').strip()

                        # Debug logging para los primeros 3 registros
                        if rows.index(r) < 3:
                            app.logger.debug(f"Material {r['id']}: cat={r['categoria']}, unit={r['uni_simbolo']}")

                    return rows
        except Exception as e:
            app.logger.error(f"Error obteniendo materiales: {e}")
            import traceback
            app.logger.error(traceback.format_exc())
            return []
    def get_unidades_habilitadas(self):
        query = """
        SELECT regID as id, unidad, singular, plural, tipovar
        FROM AD17_General.Unidades
        WHERE habilitado LIKE true;
        """
        try:
            with self.get_connection(database="AD17_General") as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query)
                    return cursor.fetchall()
        except Exception as e:
            app.logger.error(f"Error obteniendo unidades: {e}")
            return []

    def get_categorias_habilitadas(self):
        query = """
        SELECT regID AS id, categoria
        FROM AD17_Materiales.Categoria
        WHERE habilitado LIKE true;
        """
        try:
            with self.get_connection() as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query)
                    rows = cursor.fetchall()
                    for r in rows:
                        r['id'] = str(r['id']).strip() if r.get('id') is not None else None
                        r['categoria'] = (r.get('categoria') or '').strip()
                    return rows
        except Exception as e:
            app.logger.error(f"Error obteniendo categorías: {e}")
            return


    # Agregar estos métodos dentro de la clase RemoteDatabase

    def get_remote_categories_for_select(self):
        """Obtener categorías remotas para formularios con logging"""
        try:
            categories = self.get_categorias_habilitadas()
            result = [{'id': cat['id'], 'name': cat['categoria']} for cat in categories]
            app.logger.debug(f"📂 Categorías remotas obtenidas: {len(result)}")
            return result
        except Exception as e:
            app.logger.error(f"Error obteniendo categorías remotas: {e}")
            return []

    def get_remote_units_for_select(self):
        """Obtener unidades remotas para formularios con logging"""
        try:
            units = self.get_unidades_habilitadas()
            result = [{
                'id': unit['id'],
                'symbol': unit['unidad'],
                'singular': unit['singular'],
                'plural': unit['plural']
            } for unit in units]
            app.logger.debug(f"📏 Unidades remotas obtenidas: {len(result)}")
            return result
        except Exception as e:
            app.logger.error(f"Error obteniendo unidades remotas: {e}")
            return []

    def get_registro_materiales_minmax(self):
        """Obtener valores de mínimo y máximo de la tabla registro_materiales"""
        query = """
        SELECT id, minimo, maximo
        FROM AD17_Materiales.registro_materiales;
        """
        try:
            with self.get_connection(database="AD17_Materiales") as conn:
                with conn.cursor() as cursor:
                    cursor.execute(query)
                    rows = cursor.fetchall()
                    # Normalizar datos
                    for r in rows:
                        r['id'] = str(r['id']).strip() if r.get('id') is not None else None
                        r['minimo'] = float(r['minimo']) if r.get('minimo') is not None else 0
                        r['maximo'] = float(r['maximo']) if r.get('maximo') is not None else 0
                    app.logger.info(f"📊 Obtenidos {len(rows)} registros de min/max desde registro_materiales")
                    return rows
        except Exception as e:
            app.logger.error(f"Error obteniendo registro_materiales: {e}")
            import traceback
            app.logger.error(traceback.format_exc())
            return []

# Instanciar la clase después de definirla
remote_db = RemoteDatabase()


def _remote_categories_set():
    cats = remote_db.get_categorias_habilitadas()
    return { (c['categoria'] or '').strip() for c in cats if c.get('categoria') }

def _remote_materials_map_by_code():
    # Mapa code -> dict remoto
    mats = remote_db.get_materiales_habilitados()
    return { str(m['id']).strip(): m for m in mats if m.get('id') is not None }

def _hydrate_local_from_remote(local_material, remote_row):
    """Sobrescribe campos 'autoridad' desde remoto en el material local.

    Devuelve True solo si algo cambió de verdad. Importa porque ahora la
    sincronización corre dentro del request: si se tocara `updated_at` en todas
    las filas, cada pasada mandaría un UPDATE por material (miles) en lugar de
    los pocos que de verdad cambiaron.
    """
    nuevos = {}

    nombre = (remote_row.get('material') or '').strip()
    if nombre:
        nuevos['name'] = nombre

    nuevos['description'] = (remote_row.get('descripcion') or '').strip()

    # ✅ Manejo robusto de unidad
    unit = (remote_row.get('uni_simbolo') or '').strip()
    if unit:
        nuevos['unit'] = unit
    elif not local_material.unit:
        nuevos['unit'] = 'unidad'

    # ✅ Manejo robusto de categoría
    cat = (remote_row.get('categoria') or '').strip()
    if cat:
        nuevos['category'] = cat

    cambios = False
    for campo, valor in nuevos.items():
        if getattr(local_material, campo, None) != valor:
            setattr(local_material, campo, valor)
            cambios = True

    # El timestamp solo se mueve si hubo cambio real, para no ensuciar la fila.
    if cambios and hasattr(local_material, 'updated_at'):
        local_material.updated_at = now_mx()

    return cambios
def sync_materials_from_remote():
    """Sincronizar materiales desde la base de datos remota con logging mejorado"""
    try:
        app.logger.info("🔄 Iniciando sincronización de materiales...")

        # Obtener materiales remotos
        remote_materials = remote_db.get_materiales_habilitados()
        app.logger.info(f"📦 Obtenidos {len(remote_materials)} materiales de la base remota")

        # Obtener categorías válidas
        allowed_categories = _remote_categories_set()
        app.logger.info(f"📂 Categorías válidas: {allowed_categories}")

        # Todo el catálogo local en un solo SELECT. Antes se consultaba material
        # por material (~1,500 viajes a la base remota por pasada), lo que hacía
        # imposible sincronizar dentro de un request sin colgar la página.
        locales = {(m.code or '').strip(): m for m in Material.query.all()}

        synced_count = 0
        updated_count = 0
        skipped_count = 0
        errors = []

        for idx, r in enumerate(remote_materials):
            try:
                code = str(r['id']).strip()
                cat  = (r.get('categoria') or '').strip()
                unit = (r.get('uni_simbolo') or '').strip()
                name = (r.get('material') or '').strip()

                # Log de los primeros 5 para debug
                if idx < 5:
                    app.logger.debug(f"[{idx+1}] Procesando: {code} | Cat: '{cat}' | Unit: '{unit}' | Nombre: '{name}'")

                # Validar categoría
                if not cat or cat not in allowed_categories:
                    if idx < 5:
                        app.logger.warning(f"⚠️  Material {code} sin categoría válida (tiene: '{cat}')")
                    skipped_count += 1
                    continue

                # Validar unidad (usar default si no viene)
                if not unit:
                    unit = 'unidad'
                    if idx < 5:
                        app.logger.warning(f"⚠️  Material {code} sin unidad, usando default")

                # Buscar si existe localmente
                existing = locales.get(code)

                if existing:
                    # Actualizar material existente
                    if _hydrate_local_from_remote(existing, r):
                        updated_count += 1

                        if idx < 5:
                            app.logger.debug(f"✅ Actualizado: {code}")
                else:
                    # Crear nuevo material
                    new_material = Material(
                        code=code,
                        name=name or f"Material {code}",
                        description=r.get('descripcion') or '',
                        unit=unit,
                        category=cat,
                        current_stock=0,
                        min_stock=0,
                        max_stock=100,
                        unit_cost=0,
                        is_consumible=False,
                        can_recycle=False,
                        can_reuse=True
                    )
                    db.session.add(new_material)
                    # Si el remoto trajera el mismo código dos veces, la segunda
                    # vuelta lo encuentra aquí en lugar de crear un duplicado.
                    locales[code] = new_material
                    synced_count += 1

                    if idx < 5:
                        app.logger.debug(f"🆕 Creado: {code}")

            except Exception as e:
                error_msg = f"Error procesando material {r.get('id', 'unknown')}: {str(e)}"
                app.logger.error(error_msg)
                errors.append(error_msg)
                continue

        # Commit de todos los cambios
        db.session.commit()

        result_msg = f"✅ Sincronización completada: {synced_count} nuevos, {updated_count} actualizados, {skipped_count} omitidos"
        app.logger.info(result_msg)

        if errors:
            app.logger.warning(f"⚠️  Se encontraron {len(errors)} errores durante la sincronización")

        return {
            'success': True,
            'synced': synced_count,
            'updated': updated_count,
            'skipped': skipped_count,
            'total': len(remote_materials),
            'errors': errors[:10]  # Primeros 10 errores
        }

    except Exception as e:
        db.session.rollback()
        error_msg = f'Error en sincronización: {str(e)}'
        app.logger.error(error_msg)
        import traceback
        app.logger.error(traceback.format_exc())
        return {'success': False, 'error': error_msg}

def get_remote_categories_for_select():
    """Wrapper global para mantener compatibilidad"""
    return remote_db.get_remote_categories_for_select()

def get_remote_units_for_select():
    """Wrapper global para mantener compatibilidad"""
    return remote_db.get_remote_units_for_select()

def sync_minmax_from_remote():
    """Sincronizar valores mínimo y máximo desde registro_materiales remoto"""
    try:
        app.logger.info("🔄 Iniciando sincronización de mínimos y máximos...")

        # Obtener datos de min/max desde la tabla remota
        remote_minmax = remote_db.get_registro_materiales_minmax()

        if not remote_minmax:
            app.logger.warning("⚠️ No se obtuvieron registros de min/max")
            return {
                'success': False,
                'error': 'No se pudieron obtener los registros de min/max'
            }

        updated_count = 0
        not_found_count = 0
        errors = []

        # Catálogo local completo en un solo SELECT (igual que arriba).
        locales = {(m.code or '').strip(): m for m in Material.query.all()}

        for record in remote_minmax:
            try:
                mat_id = record.get('id')
                minimo = record.get('minimo', 0)
                maximo = record.get('maximo', 0)

                if not mat_id:
                    continue

                # Buscar el material local por código
                local_material = locales.get(mat_id)

                if local_material:
                    # Solo se escribe lo que cambió: una pasada sin novedades no
                    # debe generar miles de UPDATE dentro del request.
                    if (local_material.min_stock != minimo
                            or local_material.max_stock != maximo):
                        local_material.min_stock = minimo
                        local_material.max_stock = maximo
                        updated_count += 1

                        if updated_count <= 5:
                            app.logger.debug(f"✅ Actualizado {mat_id}: min={minimo}, max={maximo}")
                else:
                    not_found_count += 1
                    if not_found_count <= 5:
                        app.logger.debug(f"⚠️ Material {mat_id} no encontrado localmente")

            except Exception as e:
                error_msg = f"Error procesando material {record.get('id', 'unknown')}: {str(e)}"
                app.logger.error(error_msg)
                errors.append(error_msg)
                continue

        # Commit de todos los cambios
        db.session.commit()

        result_msg = f"✅ Sincronización min/max completada: {updated_count} actualizados, {not_found_count} no encontrados"
        app.logger.info(result_msg)

        return {
            'success': True,
            'updated': updated_count,
            'not_found': not_found_count,
            'total': len(remote_minmax),
            'errors': errors[:10]
        }

    except Exception as e:
        db.session.rollback()
        error_msg = f'Error en sincronización min/max: {str(e)}'
        app.logger.error(error_msg)
        import traceback
        app.logger.error(traceback.format_exc())
        return {'success': False, 'error': error_msg}


def write_minmax_to_remote():
    """Escribir valores min/max locales a las tablas Minimos y Maximos de la BD remota"""
    try:
        app.logger.info("📤 Iniciando escritura de min/max a BD remota...")

        # Obtener materiales locales con min/max definidos
        local_materials = Material.query.filter(
            (Material.min_stock > 0) | (Material.max_stock > 0)
        ).all()

        if not local_materials:
            app.logger.info("ℹ️ No hay materiales con min/max definidos para sincronizar")
            return {'success': True, 'updated': 0, 'message': 'No hay datos para sincronizar'}

        updated_min = 0
        updated_max = 0
        errors = []

        connection_params = {
            "host": "ad17solutions.dscloud.me",
            "port": 3307,
            "user": "IvanUriel",
            "password": "iuOp20!!25",
            "database": "AD17_Materiales",
            "charset": 'utf8mb4',
            "cursorclass": pymysql.cursors.DictCursor
        }

        conn = pymysql.connect(**connection_params)
        try:
            with conn.cursor() as cursor:
                now = now_mx()

                for mat in local_materials:
                    try:
                        mat_id = int(mat.code) if mat.code.isdigit() else mat.code

                        # Escribir en tabla Minimos si hay valor
                        if mat.min_stock > 0:
                            # Verificar si ya existe un registro para este material
                            cursor.execute("SELECT regID FROM Minimos WHERE matID = %s ORDER BY regID DESC LIMIT 1", (mat_id,))
                            existing_min = cursor.fetchone()

                            if existing_min:
                                # Actualizar el registro existente
                                cursor.execute(
                                    "UPDATE Minimos SET minimo = %s, timestamp = %s WHERE regID = %s",
                                    (mat.min_stock, now, existing_min['regID'])
                                )
                            else:
                                # Insertar nuevo registro
                                cursor.execute(
                                    "INSERT INTO Minimos (matID, minimo, timestamp) VALUES (%s, %s, %s)",
                                    (mat_id, mat.min_stock, now)
                                )
                            updated_min += 1

                        # Escribir en tabla Maximos si hay valor
                        if mat.max_stock > 0:
                            # Verificar si ya existe un registro para este material
                            cursor.execute("SELECT regID FROM Maximos WHERE matID = %s ORDER BY regID DESC LIMIT 1", (mat_id,))
                            existing_max = cursor.fetchone()

                            if existing_max:
                                # Actualizar el registro existente
                                cursor.execute(
                                    "UPDATE Maximos SET maximo = %s, timestamp = %s WHERE regID = %s",
                                    (mat.max_stock, now, existing_max['regID'])
                                )
                            else:
                                # Insertar nuevo registro
                                cursor.execute(
                                    "INSERT INTO Maximos (matID, maximo, timestamp) VALUES (%s, %s, %s)",
                                    (mat_id, mat.max_stock, now)
                                )
                            updated_max += 1

                        if (updated_min + updated_max) <= 10:
                            app.logger.debug(f"✅ Escrito {mat.code}: min={mat.min_stock}, max={mat.max_stock}")

                    except Exception as e:
                        error_msg = f"Error escribiendo material {mat.code}: {str(e)}"
                        app.logger.error(error_msg)
                        errors.append(error_msg)
                        continue

                conn.commit()

        finally:
            conn.close()

        result_msg = f"✅ Escritura min/max: {updated_min} mínimos, {updated_max} máximos actualizados"
        app.logger.info(result_msg)

        return {
            'success': True,
            'updated': updated_min + updated_max,
            'updated_min': updated_min,
            'updated_max': updated_max,
            'total': len(local_materials),
            'errors': errors[:10]
        }

    except Exception as e:
        error_msg = f'Error escribiendo a BD remota: {str(e)}'
        app.logger.error(error_msg)
        import traceback
        app.logger.error(traceback.format_exc())
        return {'success': False, 'error': error_msg}


def write_materials_to_remote():
    """
    Escribir materiales locales a la BD remota.
    NOTA: La tabla Datos usa IDs numéricos para unidad/categoría.
    Solo actualizamos nombre y descripción de materiales existentes.
    Para crear nuevos materiales, se requiere acceso a las tablas de catálogo.
    """
    try:
        app.logger.info("📤 Iniciando escritura de materiales a BD remota...")

        # Obtener todos los materiales locales
        local_materials = Material.query.all()

        if not local_materials:
            app.logger.info("ℹ️ No hay materiales para sincronizar")
            return {'success': True, 'created': 0, 'updated': 0}

        updated_count = 0
        skipped_count = 0
        errors = []

        connection_params = {
            "host": "ad17solutions.dscloud.me",
            "port": 3307,
            "user": "IvanUriel",
            "password": "iuOp20!!25",
            "database": "AD17_Materiales",
            "charset": 'utf8mb4',
            "cursorclass": pymysql.cursors.DictCursor
        }

        conn = pymysql.connect(**connection_params)
        try:
            with conn.cursor() as cursor:
                now = now_mx()

                for mat in local_materials:
                    try:
                        mat_id = int(mat.code) if mat.code.isdigit() else None

                        if not mat_id:
                            skipped_count += 1
                            continue

                        # Verificar si el material existe en tabla Datos
                        cursor.execute(
                            "SELECT regID FROM Datos WHERE matID = %s ORDER BY regID DESC LIMIT 1",
                            (mat_id,)
                        )
                        existing = cursor.fetchone()

                        if existing:
                            # Solo actualizar nombre y descripción (campos de texto)
                            cursor.execute(
                                """UPDATE Datos
                                   SET nombre = %s,
                                       descripcion = %s,
                                       reutilizable = %s,
                                       timestamp = %s
                                   WHERE regID = %s""",
                                (
                                    mat.name,
                                    mat.description or '',
                                    1 if mat.can_reuse else 0,
                                    now,
                                    existing['regID']
                                )
                            )
                            if cursor.rowcount > 0:
                                updated_count += 1
                        else:
                            # Material no existe en remoto, lo omitimos
                            # (crear nuevos requiere IDs de unidad/categoría)
                            skipped_count += 1

                        if updated_count <= 5:
                            app.logger.debug(f"✅ Material {mat.code}: {mat.name}")

                    except Exception as e:
                        error_msg = f"Error escribiendo material {mat.code}: {str(e)}"
                        app.logger.error(error_msg)
                        errors.append(error_msg)
                        continue

                conn.commit()

        finally:
            conn.close()

        result_msg = f"✅ Escritura materiales: {updated_count} actualizados, {skipped_count} omitidos"
        app.logger.info(result_msg)

        return {
            'success': True,
            'created': 0,
            'updated': updated_count,
            'skipped': skipped_count,
            'total': len(local_materials),
            'errors': errors[:10]
        }

    except Exception as e:
        error_msg = f'Error escribiendo materiales a BD remota: {str(e)}'
        app.logger.error(error_msg)
        import traceback
        app.logger.error(traceback.format_exc())
        return {'success': False, 'error': error_msg}


def write_stocks_to_remote():
    """
    Escribir stocks locales a la tabla Stocks de la BD remota.
    Esta tabla se crea con create_stocks_table.py
    """
    try:
        app.logger.info("📤 Iniciando escritura de stocks a BD remota...")

        # Obtener todos los materiales locales con stock
        local_materials = Material.query.all()

        if not local_materials:
            return {'success': True, 'synced': 0, 'message': 'No hay materiales para sincronizar'}

        connection_params = {
            "host": "ad17solutions.dscloud.me",
            "port": 3307,
            "user": "IvanUriel",
            "password": "iuOp20!!25",
            "database": "AD17_Materiales",
            "charset": 'utf8mb4',
            "cursorclass": pymysql.cursors.DictCursor
        }

        synced = 0
        updated = 0
        errors = []

        conn = pymysql.connect(**connection_params)
        try:
            with conn.cursor() as cursor:
                # Verificar si la tabla Stocks existe
                cursor.execute("SHOW TABLES LIKE 'Stocks'")
                if not cursor.fetchone():
                    return {
                        'success': False,
                        'error': 'Tabla Stocks no existe. Ejecutar: python create_stocks_table.py create'
                    }

                now = now_mx()

                for mat in local_materials:
                    try:
                        # Determinar estado del stock
                        if mat.min_stock > 0 and mat.current_stock <= mat.min_stock:
                            status = 'bajo'
                        elif mat.max_stock > 0 and mat.current_stock >= mat.max_stock:
                            status = 'alto'
                        else:
                            status = 'ok'

                        # Calcular valor total
                        total_value = mat.current_stock * (mat.unit_cost or 0)

                        # Verificar si ya existe registro para este material
                        cursor.execute(
                            "SELECT regID FROM Stocks WHERE material_code = %s LIMIT 1",
                            (mat.code,)
                        )
                        existing = cursor.fetchone()

                        if existing:
                            # Actualizar registro existente
                            cursor.execute("""
                                UPDATE Stocks SET
                                    material_name = %s,
                                    category = %s,
                                    unit = %s,
                                    current_stock = %s,
                                    min_stock = %s,
                                    max_stock = %s,
                                    unit_cost = %s,
                                    total_value = %s,
                                    last_movement = %s,
                                    status = %s,
                                    synced_at = %s
                                WHERE regID = %s
                            """, (
                                mat.name,
                                mat.category,
                                mat.unit,
                                mat.current_stock,
                                mat.min_stock,
                                mat.max_stock,
                                mat.unit_cost or 0,
                                total_value,
                                mat.last_movement,
                                status,
                                now,
                                existing['regID']
                            ))
                            updated += 1
                        else:
                            # Insertar nuevo registro
                            cursor.execute("""
                                INSERT INTO Stocks (
                                    material_code, material_name, category, unit,
                                    current_stock, min_stock, max_stock, unit_cost,
                                    total_value, last_movement, status, synced_at
                                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """, (
                                mat.code,
                                mat.name,
                                mat.category,
                                mat.unit,
                                mat.current_stock,
                                mat.min_stock,
                                mat.max_stock,
                                mat.unit_cost or 0,
                                total_value,
                                mat.last_movement,
                                status,
                                now
                            ))
                            synced += 1

                    except Exception as e:
                        errors.append(f"Error en {mat.code}: {str(e)}")
                        continue

                conn.commit()

        finally:
            conn.close()

        result_msg = f"✅ Stocks: {synced} nuevos, {updated} actualizados"
        app.logger.info(result_msg)

        return {
            'success': True,
            'synced': synced,
            'updated': updated,
            'total': len(local_materials),
            'errors': errors[:10]
        }

    except Exception as e:
        error_msg = f'Error escribiendo stocks a BD remota: {str(e)}'
        app.logger.error(error_msg)
        import traceback
        app.logger.error(traceback.format_exc())
        return {'success': False, 'error': error_msg}


# ============================================================
# SINCRONIZACIÓN SÍNCRONA (en el mismo request, sin esperar al reloj)
# ============================================================
# El scheduler de más abajo corre cada SYNC_INTERVAL_MINUTES, así que un cambio
# hecho directo en AD17_Materiales podía tardar hasta 5 minutos en aparecer en
# la app. Esto lo vuelve inmediato: antes de responder una página se le pregunta
# a la base remota si el catálogo cambió y, si cambió, se sincroniza ahí mismo.
#
# El costo de un request normal es prácticamente cero: la pregunta es una sola
# consulta de agregados (no trae filas) y encima solo se hace una vez cada
# CATALOG_CHECK_SECONDS por proceso. La sincronización completa se paga nada
# más cuando del otro lado cambió algo de verdad.

# Cada cuánto se le vuelve a preguntar a la remota. Con 3 segundos basta para
# que una recarga manual siempre traiga lo último, y alcanza para no repetir la
# consulta cuando varios usuarios cargan páginas al mismo tiempo. Se puede
# subir por entorno si algún día la remota se pone lenta.
CATALOG_CHECK_SECONDS = int(os.environ.get('AD17_CATALOG_CHECK_SECONDS', '3'))

_catalog_lock = threading.Lock()
_catalog_state = {'checked_at': None}


def get_config_value(clave):
    """Lee un valor de system_config con su propia conexión.

    A propósito no usa db.session: esto corre en before_request y no debe
    arrastrar ni ensuciar la sesión de la vista que viene después.
    """
    try:
        with db.engine.connect() as conn:
            fila = conn.execute(
                text("SELECT `value` FROM `system_config` WHERE `key` = :clave"),
                {"clave": clave},
            ).fetchone()
            return fila[0] if fila else None
    except Exception as e:
        app.logger.warning(f"No se pudo leer system_config[{clave}]: {e}")
        return None


def set_config_value(clave, valor):
    """Guarda (o actualiza) un valor en system_config con su propia conexión."""
    try:
        with db.engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO `system_config` (`key`, `value`, `updated_at`) "
                    "VALUES (:clave, :valor, :ahora) "
                    "ON DUPLICATE KEY UPDATE `value` = :valor, `updated_at` = :ahora"
                ),
                {
                    "clave": clave,
                    "valor": valor,
                    "ahora": now_mx().strftime('%Y-%m-%d %H:%M:%S'),
                },
            )
            conn.commit()
            return True
    except Exception as e:
        app.logger.warning(f"No se pudo guardar system_config[{clave}]: {e}")
        return False


def remote_catalog_fingerprint():
    """Huella del catálogo remoto: cambia si allá cambió algo.

    Es una sola consulta de agregados sobre las tablas que alimentan el
    catálogo, así que es barata aunque haya miles de materiales porque no trae
    ninguna fila:

      - ID: altas, bajas y habilitado/deshabilitado
      - Datos: cada edición inserta un regID nuevo, así que MAX(regID) la delata
      - registro_materiales: mínimos y máximos
      - Categoria: el catálogo de categorías

    Devuelve None si no se pudo calcular. En ese caso se deja el trabajo al
    scheduler, en lugar de sincronizar a ciegas en cada request.
    """
    consulta = """
        SELECT
          (SELECT CONCAT(COUNT(*), ':', COALESCE(MAX(`timestamp`), ''), ':',
                         COALESCE(SUM(CASE WHEN habilitado = TRUE THEN 1 ELSE 0 END), 0))
             FROM AD17_Materiales.ID)                   AS ids,
          (SELECT CONCAT(COUNT(*), ':', COALESCE(MAX(regID), 0), ':',
                         COALESCE(MAX(`timestamp`), ''))
             FROM AD17_Materiales.Datos)                AS datos,
          (SELECT CONCAT(COUNT(*), ':', COALESCE(SUM(minimo), 0), ':',
                         COALESCE(SUM(maximo), 0))
             FROM AD17_Materiales.registro_materiales)  AS minmax,
          (SELECT CONCAT(COUNT(*), ':', COALESCE(MAX(regID), 0))
             FROM AD17_Materiales.Categoria)            AS categorias
    """
    try:
        with remote_db.get_connection(database="AD17_Materiales") as conn:
            with conn.cursor() as cursor:
                cursor.execute(consulta)
                fila = cursor.fetchone() or {}
    except Exception as e:
        app.logger.warning(f"No se pudo calcular la huella del catálogo remoto: {e}")
        return None

    crudo = '|'.join(
        str(fila.get(col) or '') for col in ('ids', 'datos', 'minmax', 'categorias')
    )
    if not crudo.strip('|'):
        return None
    return hashlib.sha1(crudo.encode('utf-8')).hexdigest()


def ensure_catalog_fresh(forzar=False):
    """Deja el catálogo local al día antes de seguir, si hace falta.

    Devuelve un dict con lo que hizo. Nunca lanza: si la base remota no
    responde, la app sigue sirviendo lo que ya tiene.
    """
    if forzar:
        _catalog_lock.acquire()
    else:
        ultimo = _catalog_state.get('checked_at')
        if ultimo is not None and (time.monotonic() - ultimo) < CATALOG_CHECK_SECONDS:
            return {'revisado': False, 'motivo': 'dentro de la ventana'}
        # Si otro hilo del proceso ya está revisando, este sigue de largo con lo
        # que hay en lugar de formarse detrás del candado.
        if not _catalog_lock.acquire(blocking=False):
            return {'revisado': False, 'motivo': 'otro hilo revisando'}

    try:
        # Se marca antes de trabajar: si la remota falla o tarda, el siguiente
        # request no vuelve a intentarlo de inmediato.
        _catalog_state['checked_at'] = time.monotonic()

        huella = remote_catalog_fingerprint()
        if huella is None:
            return {'revisado': True, 'motivo': 'huella no disponible'}

        if not forzar and huella == get_config_value('remote_catalog_fingerprint'):
            return {'revisado': True, 'cambios': False}

        app.logger.info("🔄 El catálogo remoto cambió: sincronizando antes de responder")
        materiales = sync_materials_from_remote()
        minmax = sync_minmax_from_remote()

        # La huella se sella solo si la lectura salió bien; si falló, el
        # siguiente request lo vuelve a intentar en lugar de darlo por hecho.
        if materiales.get('success'):
            set_config_value('remote_catalog_fingerprint', huella)

        return {
            'revisado': True,
            'cambios': True,
            'materiales': materiales,
            'minmax': minmax,
        }
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        app.logger.error(f"Error en la sincronización bajo demanda: {e}")
        return {'revisado': True, 'error': str(e)}
    finally:
        _catalog_state['checked_at'] = time.monotonic()
        _catalog_lock.release()


@app.before_request
def sincronizar_catalogo_en_el_request():
    """Trae los cambios del catálogo remoto antes de responder cada página.

    Se salta lo que no mira el catálogo: estáticos, POSTs y los endpoints de API
    que las pantallas consultan en bucle (esos se apoyan en la revisión que ya
    hizo la carga de la página).
    """
    if request.method != 'GET':
        return
    if request.endpoint in (None, 'static'):
        return
    if request.path.startswith(('/static/', '/api/', '/uploads/', '/favicon')):
        return

    try:
        autenticado = bool(current_user.is_authenticated)
    except Exception:
        # Si no se puede saber, es preferible sincronizar que servir datos viejos.
        autenticado = True
    if not autenticado:
        return

    try:
        ensure_catalog_fresh()
    except Exception as e:
        app.logger.warning(f"Sincronización bajo demanda omitida: {e}")


# ============================================================
# SINCRONIZACIÓN AUTOMÁTICA PROGRAMADA
# ============================================================
SYNC_INTERVAL_MINUTES = 5  # Intervalo de sincronización en minutos

def claim_sync_slot(minutos=None):
    """Reserva el turno de sincronización para este proceso.

    Bajo WSGI la app corre en varios workers y cada uno levanta su propio
    scheduler, así que sin esto la sincronización se ejecutaría N veces en
    paralelo contra la base remota. El turno se reclama con un UPDATE
    condicional sobre system_config: solo el worker cuya escritura afecta una
    fila continúa; los demás se saltan ese ciclo.

    Devuelve True si a este proceso le toca sincronizar.
    """
    minutos = minutos or SYNC_INTERVAL_MINUTES
    ahora = now_mx()
    limite = (ahora - timedelta(minutes=minutos)).strftime('%Y-%m-%d %H:%M:%S')
    try:
        with db.engine.connect() as conn:
            conn.execute(text(
                "INSERT IGNORE INTO `system_config` (`key`, `value`) "
                "VALUES ('last_sync_at', '1970-01-01 00:00:00')"
            ))
            resultado = conn.execute(text(
                "UPDATE `system_config` SET `value` = :ahora "
                "WHERE `key` = 'last_sync_at' AND `value` <= :limite"
            ), {"ahora": ahora.strftime('%Y-%m-%d %H:%M:%S'), "limite": limite})
            conn.commit()
            return getattr(resultado, 'rowcount', 0) > 0
    except Exception as e:
        # Si no se puede leer el candado, es preferible sincronizar a quedarse
        # con datos viejos: el peor caso es repetir trabajo idempotente.
        app.logger.warning(f"No se pudo reclamar el turno de sincronización: {e}")
        return True


def scheduled_sync(forzar=False):
    """Tarea programada para sincronización bidireccional COMPLETA"""
    with app.app_context():
        if not forzar and not claim_sync_slot():
            app.logger.debug("Sincronización omitida: otro proceso ya tomó el turno")
            return
        try:
            now = now_mx().strftime('%Y-%m-%d %H:%M:%S')
            app.logger.info(f"🔄 [{now}] Ejecutando sincronización bidireccional...")

            # ========== LECTURA: BD Remota → Local ==========
            app.logger.info("   📥 LEYENDO desde BD remota...")

            # 1. Sync materiales desde remoto
            result_materials = sync_materials_from_remote()
            if result_materials['success']:
                app.logger.info(f"      Materiales: {result_materials['synced']} nuevos, {result_materials['updated']} actualizados")

            # 2. Sync min/max desde remoto
            result_minmax = sync_minmax_from_remote()
            if result_minmax['success']:
                app.logger.info(f"      Min/Max: {result_minmax['updated']} leídos")

            # ========== ESCRITURA: Local → BD Remota ==========
            app.logger.info("   📤 ESCRIBIENDO a BD remota...")

            # 3. Escribir materiales a remoto
            result_write_mat = write_materials_to_remote()
            if result_write_mat['success']:
                app.logger.info(f"      Materiales: {result_write_mat.get('created', 0)} nuevos, {result_write_mat.get('updated', 0)} actualizados")

            # 4. Escribir min/max a remoto
            result_write_minmax = write_minmax_to_remote()
            if result_write_minmax['success']:
                app.logger.info(f"      Min/Max: {result_write_minmax['updated']} escritos")

            # Escribir local → remoto cambia el catálogo remoto. Se vuelve a
            # sellar la huella: sin esto el siguiente request creería que
            # alguien editó la base a mano y repetiría la pasada completa.
            huella = remote_catalog_fingerprint()
            if huella:
                set_config_value('remote_catalog_fingerprint', huella)

            app.logger.info(f"✅ [{now}] Sincronización bidireccional completada")

        except Exception as e:
            app.logger.error(f"❌ Error en sincronización automática: {str(e)}")


# Inicializar scheduler (se activará en el bloque principal)
scheduler = BackgroundScheduler()

def start_scheduler(sync_inicial=True):
    """Inicia el scheduler de sincronización automática."""
    if not scheduler.running:
        scheduler.add_job(
            func=scheduled_sync,
            trigger='interval',
            minutes=SYNC_INTERVAL_MINUTES,
            id='sync_job',
            name='Sincronización bidireccional automática',
            replace_existing=True
        )
        scheduler.start()
        app.logger.info(f"⏰ Scheduler iniciado - Sincronización cada {SYNC_INTERVAL_MINUTES} minutos")

        if sync_inicial:
            # Al arrancar se intenta una pasada; el candado decide si toca.
            scheduled_sync()

def stop_scheduler():
    """Detiene el scheduler al cerrar la aplicación"""
    if scheduler.running:
        scheduler.shutdown()
        app.logger.info("⏰ Scheduler detenido")


# El scheduler se arrancaba solo dentro de `if __name__ == '__main__'`, así que
# bajo WSGI (PythonAnywhere) nunca corría y la sincronización con la base remota
# no ocurría nunca. Se arranca también al importar el módulo, salvo cuando se
# ejecuta un comando de consola, donde no tiene sentido dejar hilos vivos.
# claim_sync_slot() evita que varios workers sincronicen a la vez.
if __name__ != '__main__' and not any(
    arg in sys.argv for arg in ('init-db', 'seed-codes', 'sync', 'shell', 'db')
):
    try:
        start_scheduler(sync_inicial=False)
    except Exception as _e_sched:
        print(f"  ⚠️ No se pudo iniciar el scheduler de sincronización: {_e_sched}")

# Registrar función de limpieza al salir
atexit.register(stop_scheduler)

# --- Mapa de permisos por rol ---
ROLE_PERMISSIONS = {
    'requisitador': {
        'view_inventory', 'create_requisition', 'list_requisitions',
        'view_project_deliveries', 'view_movements_readonly',
        'view_tools', 'reserve_tools'
    },
    'almacenista': {
        'view_inventory', 'create_requisition', 'list_requisitions',
        'view_project_deliveries', 'view_movements_readonly',
        'register_movements', 'view_material_usage_charts',
        'view_tools', 'reserve_tools', 'manage_tools'
    },
    # Jefe de Área: solo consulta, acotada al área que tiene asignada. No
    # registra movimientos ni requisiciones; sí aparta herramienta para su área.
    'jefe_area': {
        'view_project_deliveries', 'view_movements_readonly',
        'view_tools', 'reserve_tools'
    },
    'admin': {
        '*', 'view_inventory', 'create_requisition', 'list_requisitions',
        'view_project_deliveries', 'view_movements_readonly',
        'register_movements', 'view_material_usage_charts',
        'view_costs', 'edit_records', 'edit_materials', 'delete_movement',
        'view_tools', 'reserve_tools', 'manage_tools', 'delete_tools'
    }
}

def has_perm(user, perm):
    if not user.is_authenticated:
        return False
    perms = ROLE_PERMISSIONS.get(user.role, set())
    return '*' in perms or perm in perms

def available_areas():
    """Áreas a las que se puede ligar un Jefe de Área.

    Son las mismas que usa el resto de la app: los departamentos del catálogo
    (que es lo que se guarda en request.area y en el área del movimiento) más
    las ubicaciones marcadas como área.
    """
    nombres, vistos = [], set()
    def agregar(valor):
        limpio = (valor or '').strip()
        clave = limpio.casefold()
        if limpio and clave not in vistos:
            vistos.add(clave)
            nombres.append(limpio)

    try:
        for d in Department.query.filter_by(is_active=True).order_by(Department.name).all():
            agregar(d.name)
    except Exception:
        for d in DEPARTMENTS_STATIC:
            agregar(d)
    try:
        for l in (WarehouseLocation.query
                  .filter_by(location_type='area', is_active=True)
                  .order_by(WarehouseLocation.name).all()):
            agregar(l.name)
    except Exception:
        pass
    return sorted(nombres, key=str.casefold)


def requester_from_notes(notes):
    """Rescata el solicitante incrustado en las notas ("Solicitante: X.").

    Red de seguridad: si por cualquier ruta llegara el movimiento sin el campo
    propio pero con el nombre en la nota, no se pierde el dato.
    """
    if not notes or 'Solicitante:' not in notes:
        return None
    resto = notes.split('Solicitante:', 1)[1]
    nombre = resto.split('.', 1)[0].strip()
    return nombre or None


def area_scope():
    """Área que acota lo que ve el usuario actual, o None si ve todo.

    Solo el Jefe de Área queda acotado. Devuelve None para los demás roles para
    que las consultas no cambien de comportamiento.
    """
    if not current_user.is_authenticated:
        return None
    return current_user.scoped_area


def same_area(valor, area):
    """Compara dos nombres de área sin distinguir mayúsculas ni espacios."""
    return (valor or '').strip().casefold() == (area or '').strip().casefold()


def role_required(*roles):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            if not current_user.is_authenticated or current_user.role not in roles:
                flash('Permisos insuficientes')
                return redirect(url_for('dashboard'))
            return f(*a, **kw)
        return wrapper
    return deco

def permission_required(perm):
    def deco(f):
        @wraps(f)
        def wrapper(*a, **kw):
            if not current_user.is_authenticated or not has_perm(current_user, perm):
                flash('Permisos insuficientes')
                return redirect(url_for('dashboard'))
            return f(*a, **kw)
        return wrapper
    return deco


def seed_verification_codes_fixed():
    """
    Inserta códigos de verificación fijos y permanentes
    que nunca se marcan como usados.
    """
    codes = [
        ("REQ-AB12CD", "requisitador"),
        ("ALM-34EF56", "almacenista"),
        ("ADM-7890AA", "admin"),
        ("JEF-5678BB", "jefe_area")
    ]

    for code, role in codes:
        existing = db.session.execute(
            text("SELECT 1 FROM verification_code WHERE code = :c"),
            {"c": code}
        ).first()
        if not existing:
            db.session.execute(
                text("""
                    INSERT INTO verification_code (code, role, expires_at, used_by, is_active, created_at)
                    VALUES (:code, :role, NULL, NULL, 1, :created)
                """),
                {"code": code, "role": role, "created": now_mx()}
            )
    db.session.commit()
    print("✅ Códigos de verificación fijos insertados o actualizados.")
@app.template_filter('money_if_allowed')
def money_if_allowed(value):
    try:
        if current_user.is_authenticated and has_perm(current_user, 'view_costs'):
            return f"${value:,.2f}"
        return "N/D"
    except Exception:
        return "N/D"

@app.context_processor
def inject_permissions():
    return dict(has_perm=lambda p: has_perm(current_user, p))


@app.route('/api/sync/materials', methods=['POST'])
@login_required
def api_sync_materials():
    """API para sincronizar materiales desde la base remota"""
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    result = sync_materials_from_remote()

    if result['success']:
        return jsonify({
            'success': True,
            'message': f"Sincronización completada: {result['synced']} nuevos, {result['updated']} actualizados",
            'details': result
        })
    else:
        return jsonify({
            'success': False,
            'message': f"Error en sincronización: {result['error']}"
        })

@app.route('/api/sync/minmax', methods=['POST'])
@login_required
def api_sync_minmax():
    """API para sincronizar valores min/max desde registro_materiales"""
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    result = sync_minmax_from_remote()

    if result['success']:
        return jsonify({
            'success': True,
            'message': f"Sincronización min/max completada: {result['updated']} actualizados, {result['not_found']} no encontrados",
            'details': result
        })
    else:
        return jsonify({
            'success': False,
            'message': f"Error en sincronización: {result.get('error', 'Unknown error')}"
        })


@app.route('/api/sync/write-remote', methods=['POST'])
@login_required
def api_write_to_remote():
    """API para escribir valores min/max locales a la BD remota"""
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    result = write_minmax_to_remote()

    if result['success']:
        return jsonify({
            'success': True,
            'message': f"Escritura completada: {result['updated']} materiales escritos a BD remota",
            'details': result
        })
    else:
        return jsonify({
            'success': False,
            'message': f"Error en escritura: {result.get('error', 'Unknown error')}"
        })


@app.route('/api/sync/full', methods=['POST'])
@login_required
def api_full_sync():
    """API para forzar sincronización bidireccional completa"""
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    results = {}

    # ========== LECTURA: BD Remota → Local ==========
    results['materials_read'] = sync_materials_from_remote()
    results['minmax_read'] = sync_minmax_from_remote()

    # ========== ESCRITURA: Local → BD Remota ==========
    results['materials_write'] = write_materials_to_remote()
    results['minmax_write'] = write_minmax_to_remote()
    results['stocks_write'] = write_stocks_to_remote()

    # Se resella la huella para que la revisión por request no repita de inmediato
    # el trabajo que este botón acaba de hacer.
    huella = remote_catalog_fingerprint()
    if huella:
        set_config_value('remote_catalog_fingerprint', huella)

    return jsonify({
        'success': True,
        'message': 'Sincronización bidireccional completa ejecutada',
        'details': results
    })


@app.route('/api/sync/stocks', methods=['POST'])
@login_required
def api_sync_stocks():
    """API para sincronizar stocks a BD remota"""
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    result = write_stocks_to_remote()

    if result['success']:
        return jsonify({
            'success': True,
            'message': f"Sincronización completada: {result.get('synced', 0)} nuevos, {result.get('updated', 0)} actualizados",
            'details': result
        })
    else:
        return jsonify({
            'success': False,
            'message': result.get('error', 'Error desconocido')
        })

@app.route('/api/remote/categories')
@login_required
def get_remote_categories():
    """Obtener categorías de la base remota"""
    categories = get_remote_categories_for_select()
    return jsonify({'categories': categories})

@app.route('/api/remote/units')
@login_required
def get_remote_units():
    """Obtener unidades de la base remota"""
    units = get_remote_units_for_select()
    return jsonify({'units': units})


@app.route('/api/sync/categories', methods=['POST'])
@login_required
def api_sync_categories():
    """Sincronizar categorías desde BD remota a tabla local"""
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    try:
        # Obtener categorías de BD remota
        remote_categories = remote_db.get_categorias_habilitadas()

        if not remote_categories:
            return jsonify({'success': False, 'message': 'No se encontraron categorías en BD remota'})

        synced = 0
        created = 0

        for cat in remote_categories:
            remote_id = int(cat.get('id', 0)) if cat.get('id') else None
            name = cat.get('categoria', '').strip()

            if not name:
                continue

            # Buscar por remote_id o crear
            existing = Category.query.filter_by(remote_id=remote_id).first() if remote_id else None

            if existing:
                existing.name = name
                existing.synced_at = now_mx()
                synced += 1
            else:
                # Verificar si es categoría de telas
                is_fabric = 'tela' in name.lower() or 'textil' in name.lower()

                new_cat = Category(
                    remote_id=remote_id,
                    name=name,
                    is_fabric=is_fabric,
                    synced_at=now_mx()
                )
                db.session.add(new_cat)
                created += 1

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Sincronización completada: {created} creadas, {synced} actualizadas',
            'created': created,
            'synced': synced
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'})


@app.route('/api/sync/units', methods=['POST'])
@login_required
def api_sync_units():
    """Sincronizar unidades desde BD remota a tabla local"""
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    try:
        # Obtener unidades de BD remota
        remote_units = remote_db.get_unidades_habilitadas()

        if not remote_units:
            return jsonify({'success': False, 'message': 'No se encontraron unidades en BD remota'})

        synced = 0
        created = 0

        for unit in remote_units:
            remote_id = int(unit.get('id', 0)) if unit.get('id') else None
            name = unit.get('unidad', '').strip() or unit.get('singular', '').strip()
            abbr = unit.get('singular', '').strip()

            if not name:
                continue

            # Buscar por remote_id o crear
            existing = Unit.query.filter_by(remote_id=remote_id).first() if remote_id else None

            if existing:
                existing.name = name
                existing.abbreviation = abbr
                existing.synced_at = now_mx()
                synced += 1
            else:
                new_unit = Unit(
                    remote_id=remote_id,
                    name=name,
                    abbreviation=abbr,
                    synced_at=now_mx()
                )
                db.session.add(new_unit)
                created += 1

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Sincronización completada: {created} creadas, {synced} actualizadas',
            'created': created,
            'synced': synced
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'})


@app.route('/api/materials/next-code')
@login_required
def get_next_material_code():
    """Genera el siguiente código de material automáticamente"""
    try:
        # Buscar el último código MAT-XXXX
        last_material = Material.query.filter(
            Material.code.like('MAT-%')
        ).order_by(Material.id.desc()).first()

        if last_material and last_material.code.startswith('MAT-'):
            try:
                last_num = int(last_material.code.replace('MAT-', ''))
                next_num = last_num + 1
            except ValueError:
                next_num = 1
        else:
            # Contar todos los materiales + 1
            next_num = Material.query.count() + 1

        next_code = f"MAT-{next_num:04d}"

        # Verificar que no exista
        while Material.query.filter_by(code=next_code).first():
            next_num += 1
            next_code = f"MAT-{next_num:04d}"

        return jsonify({'success': True, 'code': next_code})

    except Exception as e:
        return jsonify({'success': False, 'code': 'MAT-0001', 'error': str(e)})


@app.route('/api/materials/check-duplicate')
@login_required
def check_material_duplicate():
    """Busca materiales con nombres similares para evitar duplicados"""
    name = request.args.get('name', '').strip()

    if len(name) < 2:
        return jsonify({'materials': []})

    try:
        # Buscar materiales con nombre similar
        similar = Material.query.filter(
            Material.name.ilike(f'%{name}%')
        ).limit(5).all()

        results = [{
            'id': m.id,
            'code': m.code,
            'name': m.name,
            'category': m.category
        } for m in similar]

        return jsonify({'materials': results})

    except Exception as e:
        return jsonify({'materials': [], 'error': str(e)})

@app.route('/api/remote/materials/search')
@login_required
def search_remote_materials():
    """Buscar materiales en la base remota"""
    query = request.args.get('q', '')

    if len(query) < 2:
        return jsonify({'materials': []})

    try:
        all_materials = remote_db.get_materiales_habilitados()

        # Filtrar materiales que coincidan con la búsqueda
        filtered_materials = []
        for mat in all_materials:
            if (query.lower() in str(mat['material']).lower() or
                query.lower() in str(mat['id']).lower()):
                filtered_materials.append({
                    'id': mat['id'],
                    'name': mat['material'],
                    'unit': mat['uni_simbolo'],
                    'category': mat['categoria'],
                    'description': mat['descripcion']
                })

        return jsonify({'materials': filtered_materials[:20]})  # Limitar a 20 resultados

    except Exception as e:
        return jsonify({'error': str(e), 'materials': []})
# Función para validar datos de Excel
def validate_excel_row(row_data, row_number):
    """Valida una fila de datos de Excel"""
    errors = []

    # Validar campos requeridos
    required_fields = ['Material', 'Movimiento', 'Cantidad']
    for field in required_fields:
        if pd.isna(row_data.get(field)) or str(row_data.get(field)).strip() == '':
            errors.append(f"Campo requerido '{field}' está vacío")

    # Validar tipo de movimiento
    if not pd.isna(row_data.get('Movimiento')):
        movement_type = str(row_data['Movimiento']).lower().strip()
        if movement_type not in ['entrada', 'salida', 'retorno']:
            errors.append(f"Tipo de movimiento inválido: '{row_data['Movimiento']}'")

    # Validar cantidad
    try:
        quantity = float(row_data.get('Cantidad', 0))
        if quantity <= 0:
            errors.append("La cantidad debe ser mayor a 0")
    except (ValueError, TypeError):
        errors.append("La cantidad debe ser un número válido")

    # Validar rollos si se proporciona
    if not pd.isna(row_data.get('Rollos')):
        try:
            rollos = int(row_data['Rollos'])
            if rollos < 0:
                errors.append("Los rollos no pueden ser negativos")
        except (ValueError, TypeError):
            errors.append("Los rollos deben ser un número entero")

    return errors

# Rutas principales
@app.route('/')
@login_required
def dashboard():
    # Estadísticas generales
    total_materials = Material.query.count()
    # Solo contar materiales con min_stock > 0
    low_stock_materials = Material.query.filter(
        Material.min_stock > 0,
        Material.current_stock <= Material.min_stock
    ).count()

    # Paginación de alertas del sistema
    alerts_page = request.args.get('alerts_page', 1, type=int)

    # Tipos de alerta que pertenecen solo al contexto de stock/almacén (no relevantes para requisitadores)
    STOCK_ALERT_TYPES = ['stock_bajo', 'sin_movimiento', 'stock_critico', 'material_nuevo']

    try:
        # Requisitadores: solo ven alertas dirigidas a ellos (estado de sus propias requisiciones)
        if current_user.role == 'requisitador':
            system_alerts_query = SystemAlert.query.filter(
                SystemAlert.target_user_id == current_user.id
            ).order_by(SystemAlert.created_at.desc())
        else:
            # Admin y almacenistas: ven todo (globales + las suyas)
            system_alerts_query = SystemAlert.query.filter(
                db.or_(
                    SystemAlert.target_user_id.is_(None),
                    SystemAlert.target_user_id == current_user.id
                )
            ).order_by(SystemAlert.created_at.desc())

        system_alerts_paginated = system_alerts_query.paginate(
            page=alerts_page, per_page=100, error_out=False
        )
    except Exception:
        # Si la tabla no existe, crearla y reintentar
        db.create_all()
        if current_user.role == 'requisitador':
            system_alerts_query = SystemAlert.query.filter(
                SystemAlert.target_user_id == current_user.id
            ).order_by(SystemAlert.created_at.desc())
        else:
            system_alerts_query = SystemAlert.query.filter(
                db.or_(
                    SystemAlert.target_user_id.is_(None),
                    SystemAlert.target_user_id == current_user.id
                )
            ).order_by(SystemAlert.created_at.desc())

        system_alerts_paginated = system_alerts_query.paginate(
            page=alerts_page, per_page=100, error_out=False
        )

    # Personalizar KPIs según rol
    if current_user.role == 'requisitador':
        # KPIs propios del usuario
        req_pendientes = Request.query.filter_by(user_id=current_user.id, status='pendiente').count()
        req_completadas = Request.query.filter_by(user_id=current_user.id, status='completada').count()
        req_en_entrega  = Request.query.filter_by(user_id=current_user.id, status='en_entrega').count()
        req_total       = Request.query.filter_by(user_id=current_user.id).count()
        pending_requests = req_pendientes

        return render_template('dashboard.html',
                             total_materials=None,
                             low_stock_materials=None,
                             pending_requests=pending_requests,
                             no_movement_materials=None,
                             system_alerts=system_alerts_paginated,
                             is_requisitador=True,
                             req_total=req_total,
                             req_pendientes=req_pendientes,
                             req_completadas=req_completadas,
                             req_en_entrega=req_en_entrega)

    else:
        # Admin / Almacenista / Líder
        pending_requests = Request.query.filter_by(status='pendiente').count()

    # Materiales sin movimiento en 6 meses
    six_months_ago = now_mx() - timedelta(days=180)
    no_movement_materials = Material.query.filter(
        (Material.last_movement < six_months_ago) | (Material.last_movement.is_(None))
    ).count()

    return render_template('dashboard.html',
                         total_materials=total_materials,
                         low_stock_materials=low_stock_materials,
                         pending_requests=pending_requests,
                         no_movement_materials=no_movement_materials,
                         system_alerts=system_alerts_paginated,
                         is_requisitador=False)



@app.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username      = request.form.get('username', '').strip()
        password      = request.form.get('password', '').strip()
        selected_role = request.form.get('selected_role', '').strip().lower()  # viene del modal (opcional)

        if not username or not password:
            flash('Usuario y contraseña son requeridos.', 'danger')
            return redirect(url_for('login'))

        user = User.query.filter_by(username=username).first()
        if not user or not check_password_hash(user.password_hash, password):
            flash('Usuario o contraseña inválidos.', 'danger')
            return redirect(url_for('login'))

        # Si el modal trae un rol y no coincide, lo dejamos entrar igual pero avisamos.
        if selected_role and selected_role != (user.role or '').lower():
            flash(
                f'Ingresaste como {user.role}. (El perfil elegido en la tarjeta era "{selected_role}")',
                'info'
            )

        login_user(user)
        flash(f'¡Bienvenido, {user.username}!', 'success')
        return redirect(url_for('dashboard'))

    # GET: mostrar login
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    logout_user()
    return redirect(url_for('login'))

@app.route('/materials')
@login_required
def materials():
    """Vista de materiales con filtros mejorados"""
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '', type=str)
    category = request.args.get('category', '', type=str)
    material_type = request.args.get('type', 'materials', type=str)

    # Filtros de características
    consumibles_filter = request.args.get('consumibles', '', type=str)
    reciclables_filter = request.args.get('reciclables', '', type=str)
    reutilizables_filter = request.args.get('reutilizables', '', type=str)
    reciclados_filter = request.args.get('reciclados', '', type=str)
    error_stock_filter = request.args.get('error_stock', '', type=str)

    query = Material.query.filter(Material.is_active == True)

    # Filtro de búsqueda
    if search:
        query = query.filter(
            (Material.name.contains(search)) |
            (Material.code.contains(search))
        )

    # Filtro de categoría
    if category:
        query = query.filter_by(category=category)

    # Filtros de tipo de material
    if consumibles_filter == 'true':
        query = query.filter_by(is_consumible=True)

    if reciclables_filter == 'true':
        query = query.filter_by(can_recycle=True)

    if reutilizables_filter == 'true':
        query = query.filter_by(can_reuse=True)

    if reciclados_filter == 'true':
        query = query.filter_by(is_recycled=True)

    # Filtro de error de stock
    if error_stock_filter == 'true':
        query = query.filter(
            db.or_(
                db.and_(
                    Material.min_stock > 0,
                    Material.current_stock <= Material.min_stock
                ),
                db.and_(
                    Material.max_stock > 0,
                    Material.current_stock >= Material.max_stock
                )
            )
        )

    materials_paginated = query.order_by(Material.name).paginate(page=page, per_page=20, error_out=False)

    # Contar consumibles para badge (solo activos)
    consumibles_count = Material.query.filter_by(is_consumible=True, is_active=True).count()

    # Obtener categorías
    try:
        remote_categories = get_remote_categories_for_select()
        categories = [cat['name'] for cat in remote_categories]
    except Exception as e:
        app.logger.error(f"Error obteniendo categorías remotas: {e}")
        categories = [c[0] for c in db.session.query(Material.category).distinct().all() if c[0]]

    return render_template('materials.html',
                         materials=materials_paginated,
                         categories=categories,
                         search=search,
                         category=category,
                         material_type=material_type,
                         consumibles_filter=consumibles_filter,
                         reciclables_filter=reciclables_filter,
                         reutilizables_filter=reutilizables_filter,
                         reciclados_filter=reciclados_filter,
                         error_stock_filter=error_stock_filter,
                         consumibles_count=consumibles_count)

@app.route('/materials/add', methods=['GET', 'POST'])
@login_required
def add_material():
    if current_user.role == 'requisitador':
        flash('No tienes permisos para agregar materiales.', 'danger')
        return redirect(url_for('materials'))

    if request.method == 'POST':
        # Auto-generate material code
        last_material = Material.query.order_by(Material.id.desc()).first()
        if last_material:
            # Extract number from last code (e.g., MAT-0001 -> 1)
            try:
                last_num = int(last_material.code.split('-')[-1])
                new_code = f"MAT-{str(last_num + 1).zfill(4)}"
            except:
                new_code = f"MAT-{str(last_material.id + 1).zfill(4)}"
        else:
            new_code = "MAT-0001"

        # Verify code is unique
        while Material.query.filter_by(code=new_code).first():
            try:
                num = int(new_code.split('-')[-1])
                new_code = f"MAT-{str(num + 1).zfill(4)}"
            except:
                new_code = f"MAT-{str(Material.query.count() + 1).zfill(4)}"

        # Obtener category_id y unit_id si están usando tablas sincronizadas
        category_id = None
        unit_id = None
        category_name = request.form.get('category', '')
        unit_name = request.form.get('unit', '')

        # Buscar categoría local
        if category_name:
            cat = Category.query.filter_by(name=category_name).first()
            if cat:
                category_id = cat.id

        # Protección: si el formulario envía un diccionario serializado como string,
        # extraer solo el símbolo o nombre corto de la unidad
        if unit_name and unit_name.startswith('{'):
            try:
                import ast
                unit_dict = ast.literal_eval(unit_name)
                unit_name = unit_dict.get('symbol') or unit_dict.get('singular') or unit_dict.get('name') or unit_dict.get('abbreviation') or str(unit_dict.get('id', ''))
            except (ValueError, SyntaxError):
                pass  # dejar el valor original si no se puede parsear

        # Truncar a 50 caracteres (tamaño de la columna en BD)
        if unit_name and len(unit_name) > 50:
            unit_name = unit_name[:50]

        # Buscar unidad local
        if unit_name:
            unit = Unit.query.filter_by(name=unit_name).first()
            if not unit:
                unit = Unit.query.filter_by(abbreviation=unit_name).first()
            if unit:
                unit_id = unit.id

        # Determine if it's fabric based on category name
        is_fabric = category_name.lower() in ['tela', 'telas', 'fabric', 'fabrics'] if category_name else False

        material = Material(
            code=new_code,
            name=request.form['name'],
            description=request.form.get('description', ''),
            unit=unit_name,
            category=category_name,
            category_id=category_id,
            unit_id=unit_id,
            current_stock=float(request.form.get('current_stock', 0) or 0),
            min_stock=float(request.form.get('min_stock', 0) or 0),
            max_stock=float(request.form.get('max_stock', 0) or 0),
            unit_cost=float(request.form.get('unit_cost', 0) or 0),
            # Opciones de tela (is_fabric_roll se determina por la categoría)
            is_fabric_roll=is_fabric,
            fabric_width=float(request.form.get('fabric_width', 0) or 0) if request.form.get('fabric_width') else None,
            # Opciones de reciclaje: un material puede ser reciclable y reutilizable a la vez
            can_recycle=bool(request.form.get('can_recycle')),
            can_reuse=bool(request.form.get('can_reuse')),
            is_recycled=bool(request.form.get('is_recycled')),
            is_pre_recycled=False,  # Removed per requirements
            recycled_from_id=int(request.form.get('recycled_from_id')) if request.form.get('recycled_from_id') else None,
            is_consumible=bool(request.form.get('is_consumible'))
        )

        db.session.add(material)
        db.session.flush()  # Obtener el ID asignado por la BD sin hacer commit todavía
        # El código es exactamente igual al ID del material (requerimiento del sistema)
        material.code = str(material.id)
        db.session.commit()
        flash(f'Material "{material.name}" agregado exitosamente con código {material.code}')
        return redirect(url_for('materials'))

    # GET request - pasar categorías y unidades (locales o remotas)
    # Primero intentar cargar de tablas locales sincronizadas
    local_categories = Category.query.filter_by(is_active=True).all()
    local_units = Unit.query.filter_by(is_active=True).all()

    # Si no hay datos locales, usar remotos
    if not local_categories:
        remote_categories = get_remote_categories_for_select()
    else:
        remote_categories = [{'id': c.id, 'name': c.name, 'is_fabric': c.is_fabric} for c in local_categories]

    if not local_units:
        remote_units = get_remote_units_for_select()
    else:
        remote_units = [{'id': u.id, 'name': u.name, 'abbreviation': u.abbreviation} for u in local_units]

    # Obtener solo materiales reciclables para el dropdown "Es Reciclado"
    recyclable_materials = Material.query.filter_by(can_recycle=True).order_by(Material.name).all()

    return render_template('add_material.html',
                         remote_categories=remote_categories,
                         remote_units=remote_units,
                         recyclable_materials=recyclable_materials)

# Actualizar la ruta de requests para soportar filtros adicionales
@app.route('/requests')
@login_required
def requests():
    page = request.args.get('page', 1, type=int)
    status_filter = request.args.get('status', '', type=str)
    department_filter = request.args.get('department', '', type=str)
    incident_filter = request.args.get('incident_filter', '', type=str)
    search_filter = request.args.get('search', '', type=str)
    material_filter = request.args.get('material', '', type=str)

    client_filter = request.args.get('client', '', type=str)
    sort_by = request.args.get('sort', 'created_at_desc', type=str)

    query = Request.query.options(
        joinedload(Request.user),
        joinedload(Request.project),
        selectinload(Request.items)
    )

    # Obtener lista de clientes únicos para el filtro
    clients = db.session.query(Project.client).filter(Project.client.isnot(None), Project.client != '').distinct().order_by(Project.client).all()
    unique_clients = [c[0] for c in clients]

    # Aplicar filtros de permisos
    # Admin, requisitadores y almacenistas ven todas las requisiciones
    # Usuario regular solo ve las suyas
    if current_user.role not in ('admin', 'requisitador', 'almacenista'):
        query = query.filter_by(user_id=current_user.id)


    # Aplicar filtros
    if status_filter == 'pendientes':
        query = query.filter(Request.status.in_(['pendiente', 'pendiente_compra']))
    elif status_filter:
        query = query.filter_by(status=status_filter)

    if department_filter:
        query = query.filter_by(department=department_filter)
        
    if client_filter:
        query = query.filter(Request.project.has(Project.client == client_filter))

    if incident_filter == 'incident':
        query = query.filter_by(is_incident=True)
    elif incident_filter == 'normal':
        query = query.filter_by(is_incident=False)

    if material_filter:
        query = query.filter(
            Request.items.any(
                db.or_(
                    RequestItem.material.has(Material.name == material_filter),
                    RequestItem.new_material_name == material_filter
                )
            )
        )

    if search_filter:
        query = query.filter(
            db.or_(
                Request.request_number.contains(search_filter),
                Request.project.has(Project.name.contains(search_filter)),
                Request.project.has(Project.fp_code.contains(search_filter)),
                Request.user.has(User.username.contains(search_filter))
            )
        )

    # Ordenamiento
    if sort_by == 'created_at_asc':
        query = query.order_by(Request.created_at.asc())
    elif sort_by == 'deadline_asc':
        # Nulls last logic might be needed but for simplicity:
        query = query.order_by(Request.acquisition_deadline.asc())
    elif sort_by == 'deadline_desc':
        query = query.order_by(Request.acquisition_deadline.desc())
    elif sort_by == 'status':
        query = query.order_by(Request.status)
    else: # created_at_desc
        query = query.order_by(Request.created_at.desc())

    requests_paginated = query.paginate(page=page, per_page=20, error_out=False)

    # Obtener materiales únicos para el filtro
    unique_materials = db.session.query(Material.name).filter(
        Material.name.isnot(None), Material.name != ''
    ).distinct().order_by(Material.name).all()
    unique_materials = [m[0] for m in unique_materials]

    return render_template('requests.html',
                         requests=requests_paginated,
                         status_filter=status_filter,
                         department_filter=department_filter,
                         client_filter=client_filter,
                         incident_filter=incident_filter,
                         material_filter=material_filter,
                         search_filter=search_filter,
                         sort_by=sort_by,
                         unique_clients=unique_clients,
                         unique_materials=unique_materials)


@app.route('/api/projects/search')
@login_required
def search_report_projects():
    term = request.args.get('q', '').strip()
    if not term:
        return jsonify({'success': True, 'projects': [], 'has_more': False})
    # Escapar comodines: la búsqueda es literal y siempre parametrizada.
    pattern = '%' + term.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
    projects = Project.query.filter(db.or_(
        Project.fp_code.ilike(pattern, escape='!'),
        Project.name.ilike(pattern, escape='!'),
        Project.client.ilike(pattern, escape='!')
    )).order_by((Project.fp_code == term).desc(), Project.fp_code.desc(), Project.name).limit(51).all()
    return jsonify({'success': True, 'has_more': len(projects) > 50, 'projects': [
        {'id': p.id, 'fp_code': p.fp_code, 'name': p.name, 'client': p.client or ''}
        for p in projects[:50]
    ]})


def _enrich_report_materials(project, materials):
    """Completa el resumen del FP sin pisar lo que ya dice el procedimiento.

    sp_resumen_fp devuelve una fila por (área, material) y trae material_id,
    quantity_supplied y quantity_to_purchase ya calculados para esa área. Esos
    valores mandan: antes se sobrescribían con un cálculo local agregado de todo
    el proyecto, así que un material presente en dos áreas mostraba el mismo
    número en ambas en lugar del suyo.

    Lo local solo se usa como respaldo, para una revisión del procedimiento que
    no devolviera esas columnas.
    """
    def numero(valor):
        try:
            return round(float(valor or 0), 4)
        except (TypeError, ValueError):
            return 0.0

    faltan_datos = [f for f in materials
                    if f.get('quantity_supplied') is None or f.get('quantity_to_purchase') is None]

    por_id, por_codigo, por_nombre = {}, {}, {}
    if faltan_datos:
        filas = (db.session.query(RequestItem, Material)
                 .join(Request, RequestItem.request_id == Request.id)
                 .outerjoin(Material, RequestItem.material_id == Material.id)
                 .filter(Request.project_id == project.id,
                         RequestItem.item_status != 'cancelado')
                 .all())

        def acumular(destino, clave, item, material):
            if not clave:
                return
            datos = destino.setdefault(clave, {
                'material_id': material.id if material else None,
                'code': material.code if material else (item.new_material_code or ''),
                'supplied': 0.0, 'pending_purchase': 0.0,
            })
            datos['supplied'] += float(item.quantity_supplied or 0)
            datos['pending_purchase'] += item_pending_purchase(item)

        for item, material in filas:
            nombre = (material.name if material else item.new_material_name) or ''
            codigo = (material.code if material else item.new_material_code) or ''
            if material:
                acumular(por_id, material.id, item, material)
            acumular(por_codigo, codigo.strip().casefold(), item, material)
            acumular(por_nombre, nombre.strip().casefold(), item, material)

    # Código del material: el procedimiento no lo devuelve, así que se resuelve
    # del catálogo local por id, en una sola consulta.
    ids = {f.get('material_id') for f in materials if f.get('material_id')}
    codigos = {}
    if ids:
        codigos = {m.id: m.code for m in Material.query.filter(Material.id.in_(ids)).all()}

    for fila in materials:
        mat_id = fila.get('material_id') or fila.get('id')

        respaldo = None
        if fila.get('quantity_supplied') is None or fila.get('quantity_to_purchase') is None:
            for clave, mapa in ((mat_id, por_id),
                                (str(fila.get('code') or '').strip().casefold(), por_codigo),
                                (str(fila.get('name') or '').strip().casefold(), por_nombre)):
                if clave and clave in mapa:
                    respaldo = mapa[clave]
                    break

        fila['material_id'] = mat_id or (respaldo or {}).get('material_id')
        fila['code'] = (fila.get('code') or codigos.get(fila['material_id'])
                        or (respaldo or {}).get('code') or '')

        # Lo abastecido y lo pendiente de compra los da el procedimiento por área.
        fila['quantity_supplied'] = (numero(fila['quantity_supplied'])
                                     if fila.get('quantity_supplied') is not None
                                     else round((respaldo or {}).get('supplied', 0.0), 4))
        fila['quantity_pending_purchase'] = (numero(fila['quantity_to_purchase'])
                                             if fila.get('quantity_to_purchase') is not None
                                             else round((respaldo or {}).get('pending_purchase', 0.0), 4))
    return materials


@app.route('/api/projects/<int:project_id>/report')
@login_required
def project_report(project_id):
    project = Project.query.get_or_404(project_id)
    try:
        report = read_project_report(db.engine, project.fp_code)
        # El Jefe de Área solo ve los materiales de su área.
        area = area_scope()
        if area:
            report['materials'] = [m for m in report.get('materials', [])
                                   if same_area(m.get('area'), area)]
            report['requests'] = [r for r in report.get('requests', [])
                                  if same_area(r.get('area') or r.get('department'), area)]
            report['scoped_area'] = area
        report['materials'] = _enrich_report_materials(project, report.get('materials', []))
        report['project'] = {
            'id': project.id, 'fp_code': project.fp_code, 'name': project.name,
            'client': project.client or '',
            'delivery_date': project.delivery_date.isoformat() if project.delivery_date else None
        }
        return jsonify({'success': True, **report})
    except Exception:
        app.logger.exception('Error al leer resumen de FP %s', project.fp_code)
        return jsonify({'success': False, 'message': 'No se pudo cargar el resumen del proyecto. Intenta nuevamente.'}), 500


@app.route('/api/projects/active-with-requests')
@login_required
def api_active_projects():
    """Devuelve proyectos activos con requisiciones pendientes (carga lazy para tab Proyectos Activos)"""
    try:
        projects = Project.query.options(
            selectinload(Project.requests).selectinload(Request.items).joinedload(RequestItem.material)
        ).join(Request).filter(
            Request.status.notin_(['completada', 'cancelada'])
        ).distinct().order_by(Project.fp_code.desc()).all()

        result = []
        for p in projects:
            active_reqs = [r for r in p.requests if r.status not in ('completada', 'cancelada')]
            # Consolidar materiales
            materials_map = {}
            for r in active_reqs:
                for item in r.items:
                    mat_key = item.material.code if item.material else (item.new_material_code or 'unknown')
                    mat_name = item.material.name if item.material else (item.new_material_name or 'Desconocido')
                    mat_unit = item.material.unit if item.material else (item.new_material_unit or 'uds')
                    if mat_key not in materials_map:
                        materials_map[mat_key] = {'name': mat_name, 'unit': mat_unit, 'total_requested': 0, 'total_delivered': 0, 'will_return': False}
                    materials_map[mat_key]['total_requested'] += item.quantity_requested
                    materials_map[mat_key]['total_delivered'] += (item.quantity_delivered or 0)
                    if item.will_return:
                        materials_map[mat_key]['will_return'] = True

            pending = sum(1 for r in active_reqs if r.status == 'pendiente')
            pending_buy = sum(1 for r in active_reqs if r.status == 'pendiente_compra')
            supplied = sum(1 for r in active_reqs if r.status == 'abastecido')

            result.append({
                'id': p.id,
                'fp_code': p.fp_code,
                'name': p.name,
                'client': p.client or '',
                'delivery_date': p.delivery_date.strftime('%d/%m/%Y') if p.delivery_date else '-',
                'stats': {'pending': pending, 'pending_buy': pending_buy, 'supplied': supplied},
                'requests': [{
                    'id': r.id,
                    'request_number': r.request_number,
                    'department': r.department,
                    'area': r.area or '',
                    'status': r.status,
                    'is_incident': r.is_incident,
                    'username': r.user.username if r.user else '',
                    'created_at': r.created_at.strftime('%d/%m/%Y') if r.created_at else '-',
                    'acquisition_deadline': r.acquisition_deadline.strftime('%d/%m/%Y') if r.acquisition_deadline else None,
                } for r in active_reqs],
                'materials': [{'code': k, **v} for k, v in materials_map.items()]
            })

        return jsonify({'success': True, 'projects': result})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/projects/all-list')
@login_required
def api_all_projects():
    """Devuelve todos los proyectos con conteo de requisiciones (carga lazy para tab Todos los Proyectos)"""
    try:
        projects = db.session.query(
            Project.id,
            Project.fp_code,
            Project.name,
            Project.client,
            Project.delivery_date,
            Project.production_start,
            Project.assembly_date,
            func.count(Request.id).label('req_count')
        ).outerjoin(Request).group_by(Project.id).order_by(Project.fp_code.desc()).limit(100).all()

        result = [{
            'id': p.id,
            'fp_code': p.fp_code,
            'name': p.name,
            'client': p.client or '-',
            'delivery_date': p.delivery_date.strftime('%d/%m/%Y') if p.delivery_date else '-',
            'production_start': p.production_start.strftime('%d/%m/%Y') if p.production_start else '-',
            'assembly_date': p.assembly_date.strftime('%d/%m/%Y') if p.assembly_date else '-',
            'req_count': p.req_count or 0
        } for p in projects]

        return jsonify({'success': True, 'projects': result})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
# Agregar estas rutas a tu app.py existente
# Asegúrate de tener estos imports al inicio de tu app.py:
# from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, send_file, current_app
@app.route('/search_fp', methods=['GET'])
@login_required
def search_fp():
    """Ruta para buscar proyectos por FP - corregida para retornar formato correcto"""
    fp = request.args.get('fp', '').strip()
    app.logger.debug("search_fp: FP recibido: '%s'", fp)

    if not fp:
        app.logger.debug("search_fp: FP vacío")
        return jsonify({"success": False, "error": "No se proporcionó un FP"}), 400

    try:
        # Primero buscar en la base de datos local
        local_projects = Project.query.filter(
            Project.fp_code.like(f'{fp}%')
        ).all()

        local_results = []
        for project in local_projects:
            local_results.append({
                'id': project.id,
                'fp_code': project.fp_code,
                'nombre': project.name,
                'cliente': project.client or 'Sin cliente',
                'source': 'local'
            })

        if local_results:
            app.logger.debug("search_fp: Encontrados %d proyectos locales", len(local_results))
            return jsonify({"success": True, "data": local_results})

        # Si no hay resultados locales, buscar en la base remota
        app.logger.debug("search_fp: Conectando a la base de datos remota...")

        with remote_db.get_connection(database="AD17_Proyectos") as conn:
            with conn.cursor() as cursor:
                query = """
                    SELECT i.regID AS fp,
                           d.nombre AS proyecto,
                           c.nombre AS cliente
                    FROM (SELECT * FROM AD17_Proyectos.ID WHERE regID LIKE %s) AS i
                    LEFT JOIN (SELECT * FROM AD17_Proyectos.Datos
                               WHERE regID IN (SELECT MAX(regID) FROM AD17_Proyectos.Datos GROUP BY fp)) AS d
                      ON d.fp LIKE i.regID
                    LEFT JOIN (SELECT * FROM AD17_Clientes.Datos
                               WHERE regID IN (SELECT MAX(regID) FROM AD17_Clientes.Datos GROUP BY cliID)) AS c
                      ON c.cliID LIKE d.cliente
                    ORDER BY fp DESC;
                """
                param = fp + '%'
                app.logger.debug("search_fp: Ejecutando query con parámetro: '%s'", param)
                cursor.execute(query, (param,))
                remote_results = cursor.fetchall()
                app.logger.debug("search_fp: Query ejecutada. Resultados: %s", remote_results)

        # Procesar resultados remotos
        final_results = []
        for remote_project in remote_results:
            fp_value = str(remote_project['fp'])
            project_name = remote_project['proyecto'] or f"Proyecto {fp_value}"
            client_name = remote_project['cliente'] or "Cliente desconocido"

            # Verificar si ya existe localmente
            existing_project = Project.query.filter_by(fp_code=fp_value).first()

            if not existing_project:
                try:
                    # Crear el proyecto localmente
                    from datetime import date, timedelta
                    today = today_mx()

                    new_project = Project(
                        fp_code=fp_value,
                        name=project_name,
                        client=client_name,
                        delivery_date=today + timedelta(days=365),
                        production_start=today,
                        assembly_date=today + timedelta(days=300),
                        status='activo'
                    )
                    db.session.add(new_project)
                    db.session.commit()
                    project_id = new_project.id
                    app.logger.debug("search_fp: Creado proyecto local con ID %d", project_id)
                except Exception as e:
                    db.session.rollback()
                    app.logger.error("search_fp: Error creando proyecto: %s", str(e))
                    continue
            else:
                project_id = existing_project.id
                project_name = existing_project.name
                
                # Actualizar el cliente si no lo tenía internamente
                if existing_project.client is None or existing_project.client.strip() == '':
                    try:
                        existing_project.client = client_name
                        db.session.commit()
                        app.logger.debug(f"search_fp: Cliente actualizado localmente para el FP {fp_value}")
                    except Exception as e:
                        db.session.rollback()
                        app.logger.error("search_fp: Error actualizando cliente de proyecto: %s", str(e))
                app.logger.debug("search_fp: Proyecto ya existía con ID %d", project_id)

            final_results.append({
                'id': project_id,
                'fp_code': fp_value,
                'nombre': project_name,
                'cliente': client_name,
                'source': 'remote'
            })

        app.logger.debug("search_fp: Retornando %d datos.", len(final_results))
        return jsonify({"success": True, "data": final_results})

    except Exception as e:
        app.logger.error("Error en search_fp: %s", str(e))
        return jsonify({"success": False, "error": "Error interno en la búsqueda"}), 500

@app.route('/api/project_details/<fp_code>', methods=['GET'])
@login_required
def get_project_details(fp_code):
    """Obtiene los detalles de un proyecto desde la base de datos remota para el tooltip"""
    if not fp_code:
        return jsonify({"success": False, "error": "No se proporcionó un FP"}), 400

    try:
        with remote_db.get_connection(database="AD17_Proyectos") as conn:
            with conn.cursor() as cursor:
                query = """
                    SELECT d.nombre AS proyecto,
                           c.nombre AS cliente,
                           v.nombre AS vendedora,
                           l.nombre AS lider
                    FROM AD17_Proyectos.ID AS i
                    LEFT JOIN (SELECT * FROM AD17_Proyectos.Datos 
                               WHERE regID IN (SELECT MAX(regID) FROM AD17_Proyectos.Datos GROUP BY fp)) AS d 
                      ON d.fp = i.regID
                    LEFT JOIN (SELECT * FROM AD17_Clientes.Datos 
                               WHERE regID IN (SELECT MAX(regID) FROM AD17_Clientes.Datos GROUP BY cliID)) AS c 
                      ON c.cliID = d.cliente
                    LEFT JOIN (SELECT * FROM AD17_Vendedores.Datos 
                               WHERE regID IN (SELECT MAX(regID) FROM AD17_Vendedores.Datos GROUP BY vendID)) AS v 
                      ON v.vendID = d.vendedora
                    LEFT JOIN (SELECT * FROM AD17_Lideres.Datos 
                               WHERE regID IN (SELECT MAX(regID) FROM AD17_Lideres.Datos GROUP BY lideID)) AS l 
                      ON l.lideID = d.lider
                    WHERE i.regID = %s;
                """
                cursor.execute(query, (fp_code,))
                result = cursor.fetchone()

        if result:
            return jsonify({
                "success": True,
                "data": {
                    "nombre": result['proyecto'] or "No especificado",
                    "cliente": result['cliente'] or "No especificado",
                    "vendedora": result['vendedora'] or "No especificado",
                    "lider": result['lider'] or "No especificado"
                }
            })
        else:
            # Fallback a base de datos local si no se encuentra remoto
            local_project = Project.query.filter_by(fp_code=fp_code).first()
            if local_project:
                return jsonify({
                    "success": True,
                    "data": {
                        "nombre": local_project.name,
                        "cliente": local_project.client or "No especificado",
                        "vendedora": "No disponible",
                        "lider": "No disponible"
                    }
                })
            return jsonify({"success": False, "error": "Proyecto no encontrado"}), 404
            
    except Exception as e:
        app.logger.error(f"Error al obtener detalles del proyecto {fp_code}: {e}")
        return jsonify({"success": False, "error": str(e)}), 500
@app.route('/requests/new', methods=['GET', 'POST'])
@login_required
def new_request():
    """Ruta para crear nueva requisición - VERSIÓN CORREGIDA"""
    if request.method == 'POST':
        print("\n" + "="*60)
        print("🚀 NUEVA REQUISICIÓN - INICIO")
        print("="*60)

        try:
            # ===== 1. VALIDAR DATOS RECIBIDOS =====
            print("\n📥 DATOS RECIBIDOS:")
            print(f"  - Content-Type: {request.content_type}")
            print(f"  - Form keys: {list(request.form.keys())}")

            # Obtener todos los campos
            project_id = request.form.get('project_id')
            department = request.form.get('department', '').strip()
            materials_json = request.form.get('materials_json')

            print(f"  - project_id: {project_id}")
            print(f"  - department: {department}")
            print(f"  - materials_json length: {len(materials_json) if materials_json else 0}")

            # ===== 2. VALIDAR PROJECT_ID =====
            if not project_id or project_id == '' or project_id == 'null':
                error_msg = f'Debe seleccionar un proyecto válido. Project ID recibido: "{project_id}"'
                print(f"❌ ERROR: {error_msg}")
                return jsonify({
                    'success': False,
                    'message': error_msg
                }), 400

            # Convertir a entero
            try:
                project_id = int(project_id)
                if project_id <= 0:
                    error_msg = f'ID de proyecto inválido: {project_id}'
                    print(f"❌ ERROR: {error_msg}")
                    return jsonify({
                        'success': False,
                        'message': error_msg
                    }), 400
            except (ValueError, TypeError) as e:
                error_msg = f'ID de proyecto no es un número válido: {project_id}'
                print(f"❌ ERROR: {error_msg}")
                return jsonify({
                    'success': False,
                    'message': error_msg
                }), 400

            print(f"✅ Project ID válido: {project_id}")

            # ===== 3. BUSCAR PROYECTO =====
            project = Project.query.get(project_id)
            if not project:
                error_msg = f'Proyecto con ID {project_id} no encontrado'
                print(f"❌ ERROR: {error_msg}")
                return jsonify({
                    'success': False,
                    'message': error_msg
                }), 404

            print(f"✅ Proyecto encontrado: {project.name} (FP: {project.fp_code})")

            # ===== 4. VALIDAR DEPARTMENT =====
            if not department:
                error_msg = 'Debe seleccionar un departamento'
                print(f"❌ ERROR: {error_msg}")
                return jsonify({
                    'success': False,
                    'message': error_msg
                }), 400

            print(f"✅ Departamento válido: {department}")

            # ===== 5. VALIDAR MATERIALS_JSON =====
            if not materials_json:
                error_msg = 'No se recibieron materiales'
                print(f"❌ ERROR: {error_msg}")
                return jsonify({
                    'success': False,
                    'message': error_msg
                }), 400

            # Parsear JSON de materiales
            import json
            try:
                materials_list = json.loads(materials_json)
                if not materials_list or not isinstance(materials_list, list):
                    error_msg = 'Lista de materiales vacía o inválida'
                    print(f"❌ ERROR: {error_msg}")
                    return jsonify({
                        'success': False,
                        'message': error_msg
                    }), 400

                print(f"✅ Materiales parseados: {len(materials_list)} items")
                for idx, mat in enumerate(materials_list, 1):
                    print(f"   {idx}. {mat.get('code')} - {mat.get('name')} x {mat.get('quantity')}")

            except json.JSONDecodeError as e:
                error_msg = f'Error al parsear JSON de materiales: {str(e)}'
                print(f"❌ ERROR: {error_msg}")
                return jsonify({
                    'success': False,
                    'message': error_msg
                }), 400

            # ===== 6. CREAR REQUISICIÓN =====
            print("\n📝 CREANDO REQUISICIÓN...")

            # Generar número de requisición en formato RQ-{FP}-{CONTADOR}
            fp_code = project.fp_code or str(project.id)
            # Generar número único verificando que no exista
            counter = 1
            while True:
                req_number = f"RQ-{fp_code}-{counter:02d}"
                if not Request.query.filter_by(request_number=req_number).first():
                    break
                counter += 1
            print(f"  - Número generado: {req_number}")

            # Procesar fechas
            acquisition_deadline = None
            production_start = None
            assembly_start = None
            assembly_end = None

            # Fecha límite de adquisición
            if request.form.get('acquisition_deadline'):
                try:
                    acquisition_deadline = datetime.strptime(request.form['acquisition_deadline'], '%Y-%m-%d').date()
                    print(f"  - Fecha límite adquisición: {acquisition_deadline}")
                except ValueError as e:
                    print(f"⚠️ Advertencia: Fecha límite adquisición inválida: {e}")

            # Fecha inicio producción
            if request.form.get('production_start_date'):
                try:
                    production_start = datetime.strptime(request.form['production_start_date'], '%Y-%m-%d').date()
                    print(f"  - Fecha inicio producción: {production_start}")
                except ValueError as e:
                    print(f"⚠️ Advertencia: Fecha inicio producción inválida: {e}")

            # Fechas de montaje
            if request.form.get('assembly_start_date'):
                try:
                    assembly_start = datetime.strptime(request.form['assembly_start_date'], '%Y-%m-%d').date()
                    print(f"  - Fecha inicio montaje: {assembly_start}")
                except ValueError as e:
                    print(f"⚠️ Advertencia: Fecha inicio montaje inválida: {e}")

            if request.form.get('assembly_end_date'):
                try:
                    assembly_end = datetime.strptime(request.form['assembly_end_date'], '%Y-%m-%d').date()
                    print(f"  - Fecha fin montaje: {assembly_end}")
                except ValueError as e:
                    print(f"⚠️ Advertencia: Fecha fin montaje inválida: {e}")

            # Crear objeto Request con nuevos campos
            is_incident = request.form.get('is_incident') == 'on'
            incident_id_val = request.form.get('incident_id', '').strip() if is_incident else None

            new_req = Request(
                request_number=req_number,
                project_id=project.id,
                user_id=current_user.id,
                department=department,
                # Campos para compatibilidad con BD existente (NOT NULL constraints)
                area=department,
                request_type='interno',  # Valor por defecto ya que se eliminó del UI
                is_incident=is_incident,
                incident_id=incident_id_val or None,
                # Nuevos campos
                acquisition_deadline=acquisition_deadline,
                production_start_date=production_start,
                assembly_start_date=assembly_start,
                assembly_end_date=assembly_end,
                has_returns=False,  # Se actualizará si hay materiales con will_return
                notes=request.form.get('notes', '')
            )

            db.session.add(new_req)
            try:
                db.session.flush()  # Obtener el ID
            except Exception as e:
                db.session.rollback()
                # Si hay error de duplicado, intentar con siguiente número
                if 'Duplicate entry' in str(e):
                    counter += 1
                    req_number = f"RQ-{fp_code}-{counter:02d}"
                    new_req.request_number = req_number
                    db.session.add(new_req)
                    db.session.flush()
                else:
                    raise

            print(f"✅ Requisición creada con ID: {new_req.id}")

            # ===== 8. PROCESAR MATERIALES =====
            print(f"\n📦 PROCESANDO {len(materials_list)} MATERIALES...")

            items_created = 0
            new_materials_created = 0

            for idx, material_data in enumerate(materials_list, 1):
                print(f"\n  [{idx}/{len(materials_list)}] Procesando: {material_data.get('name')}")

                try:
                    # Determinar si es material nuevo o existente
                    material_id = None
                    is_new = material_data.get('is_new_material', False)

                    if not is_new:
                        material_id = material_data.get('material_id')
                        if material_id:
                            print(f"    → Material existente ID: {material_id}")
                    else:
                        # CREAR EL MATERIAL DIRECTAMENTE ANTES DEL REQUEST ITEM
                        new_material = Material(
                            code="TEMP", # Temporal
                            name=material_data.get('name'),
                            unit=material_data.get('unit'),
                            category=material_data.get('category'),
                            description=f"Material creado desde requisición {req_number}",
                            current_stock=0,
                            min_stock=0,
                            max_stock=0,
                            unit_cost=0
                        )
                        db.session.add(new_material)
                        db.session.flush() # Para obtener ID
                        new_material.code = str(new_material.id) # Asegurar que code = id
                        material_id = new_material.id
                        print(f"    ✅ Material nuevo agregado al catálogo con ID: {material_id}")
                        new_materials_created += 1

                    # Procesar fecha de retorno
                    return_date = None
                    if material_data.get('return_expected_date'):
                        try:
                            return_date = datetime.strptime(
                                material_data['return_expected_date'],
                                '%Y-%m-%d'
                            ).date()
                            print(f"    → Fecha retorno: {return_date}")
                        except ValueError:
                            print(f"    ⚠️ Fecha retorno inválida, se omitirá")

                    # Crear RequestItem (ya con material_id resuelto)
                    item = RequestItem(
                        request_id=new_req.id,
                        material_id=material_id,
                        # El material ya queda relacionado vía material_id, pero varias vistas
                        # (p.ej. impresión de requisición) siguen leyendo estos campos cuando
                        # is_new_material=True, así que se replican aquí para no mostrar "None".
                        new_material_code=new_material.code if is_new else None,
                        new_material_name=material_data.get('name') if is_new else None,
                        new_material_unit=material_data.get('unit') if is_new else None,
                        new_material_category=material_data.get('category') if is_new else None,
                        is_new_material=is_new,
                        quantity_requested=float(material_data['quantity']),
                        item_type=material_data.get('item_type', 'nuevo'),
                        will_return=material_data.get('will_return', False),
                        return_expected_date=return_date,
                        notes=material_data.get('notes', '')
                    )

                    db.session.add(item)
                    items_created += 1
                    print(f"    ✅ Item de requisición creado")

                except Exception as item_error:
                    print(f"    ❌ ERROR procesando material: {str(item_error)}")
                    raise  # Re-lanzar para que se capture en el try principal

            # ===== 8. COMMIT =====
            print(f"\n💾 GUARDANDO EN BASE DE DATOS...")

            # Actualizar has_returns si algún material tiene will_return = True
            has_any_returns = any(mat.get('will_return', False) for mat in materials_list)
            if has_any_returns:
                new_req.has_returns = True
                print(f"  - Requisición tiene devoluciones pendientes")

            db.session.commit()

            print(f"✅ REQUISICIÓN GUARDADA EXITOSAMENTE")
            print(f"  - Número: {req_number}")
            print(f"  - Items creados: {items_created}")
            print(f"  - Nuevos materiales: {new_materials_created}")
            print("="*60 + "\n")

            # === ALERTA DEL SISTEMA: Alta de Requisición (para todos) ===
            create_system_alert(
                alert_type='requisicion_alta',
                message=f'Alta de Requisicion {req_number}, para el proyecto {fp_code}, generada por {current_user.username}',
                severity='info',
                target_user_id=None,
                request_id=new_req.id
            )
            # Notificar a los líderes del departamento que se creo la requisicion
            notify_leaders(
                department=new_req.department,
                alert_type='requisicion_alta',
                message=f'Nueva requisición {req_number} (FP: {fp_code}) generada por {current_user.username}',
                severity='info',
                request_id=new_req.id
            )

            # === AUDIT LOG: CREATE ===
            log_change('request', new_req.id, 'CREATE',
                       notes=f'Nueva requisición {req_number} — FP: {fp_code}')

            # ===== 10. RESPUESTA =====
            return jsonify({
                'success': True,
                'message': 'Requisición creada exitosamente',
                'request_number': req_number,
                'redirect_url': url_for('requests')
            })

        except Exception as e:
            db.session.rollback()
            error_msg = f'Error al crear requisición: {str(e)}'
            print(f"\n❌ ERROR GENERAL:")
            print(f"  {error_msg}")

            import traceback
            print("\n📋 TRACEBACK:")
            traceback.print_exc()
            print("="*60 + "\n")

            return jsonify({
                'success': False,
                'message': error_msg
            }), 500

    # GET request - mostrar formulario
    remote_units = remote_db.get_unidades_habilitadas()
    remote_categories = remote_db.get_categorias_habilitadas()
    return render_template('new_request.html',
                         remote_units=remote_units,
                         remote_categories=remote_categories)

# 2. NUEVA RUTA: Obtener departamentos únicos que han hecho requisiciones para un FP
@app.route('/api/stock/departments-by-fp')
@login_required
def get_departments_by_fp():
    """Retorna los departamentos que han hecho requisiciones para un FP específico"""
    fp_code = request.args.get('fp_code')

    if not fp_code:
        return jsonify({'success': False, 'departments': []})

    # Buscar el proyecto
    project = Project.query.filter_by(fp_code=fp_code).first()
    if not project:
        return jsonify({'success': False, 'departments': []})

    # Obtener departamentos únicos de las requisiciones de este proyecto
    departments = db.session.query(Request.department).filter(
        Request.project_id == project.id,
        Request.department.isnot(None),
        Request.department != ''
    ).distinct().all()

    # Convertir a lista simple
    dept_list = [dept[0] for dept in departments if dept[0]]

    return jsonify({
        'success': True,
        'departments': dept_list
    })



# También necesitas asegurarte de que tengas esta ruta para buscar materiales
@app.route('/api/materials/search')
@login_required
def search_materials():
    """Buscar materiales para el autocompletado.

    Búsqueda por tokens: divide la consulta en palabras y exige que TODAS
    aparezcan (en cualquier orden, con o sin palabras intermedias) en alguno
    de los campos buscables (nombre, código, descripción, categoría).
    Así "algodon rojo" encuentra "Tela de algodón color rojo" y también
    "rojo algodon" trae el mismo resultado.
    """
    query = request.args.get('q', '')
    # Normalizar: separar por espacios y descartar tokens vacíos
    tokens = [t for t in query.strip().split() if t]
    if not tokens:
        return jsonify({'materials': []})

    filters = [Material.is_active == True]
    for token in tokens:
        like = f'%{token}%'
        filters.append(db.or_(
            Material.name.ilike(like),
            Material.code.ilike(like),
            Material.description.ilike(like),
            Material.category.ilike(like),
        ))

    materials = Material.query.filter(*filters).limit(100).all()

    materials_data = []
    for material in materials:
        materials_data.append({
            'id': material.id,
            'code': material.code,
            'name': material.name,
            'unit': material.unit,
            'category': material.category,
            'current_stock': material.current_stock,
            'min_stock': material.min_stock,
            # is_recycled: True = material ES reciclado, False = material es Nuevo/Reutilizado
            'is_recycled': bool(material.is_recycled),
        })

    return jsonify({'materials': materials_data})
@app.route('/api/requests/<int:request_id>/details')
@login_required
def get_request_details(request_id):
    """Obtener detalles completos de una requisición"""
    try:
        req = Request.query.get_or_404(request_id)

        # Verificar permisos: admin, lider, almacenista, requisitador o el propio creador
        if not (current_user.role in ['admin', 'almacenista', 'requisitador'] or
                current_user.is_leader or
                req.user_id == current_user.id):
            return jsonify({'success': False, 'message': 'Sin permisos para ver esta requisición'})

        # Preparar datos de materiales
        items_data = []
        for item in req.items:
            item_data = {
                'id': item.id,
                'quantity_requested': item.quantity_requested,
                'quantity_delivered': item.quantity_delivered,
                'item_type': item.item_type,
                'will_return': item.will_return,
                'return_expected_date': item.return_expected_date.isoformat() if item.return_expected_date else None,
                'notes': item.notes,
                'is_new_material': item.is_new_material
            }

            # Si el material ya está vinculado en BD (material_id siempre debería estar), usarlo
            if item.material:
                item_data.update({
                    'code': item.material.code,
                    'name': item.material.name,
                    'unit': item.material.unit,
                    'category': item.material.category,
                    'current_stock': item.material.current_stock
                })
            elif item.is_new_material:
                # Fallback a campos legacy si aún existen
                item_data.update({
                    'code': item.new_material_code or 'N/A',
                    'name': item.new_material_name or 'Sin nombre',
                    'unit': item.new_material_unit or '',
                    'category': item.new_material_category or ''
                })
            else:
                item_data.update({'code': 'N/A', 'name': 'Material no encontrado', 'unit': '', 'category': ''})

            items_data.append(item_data)

        request_data = {
            'id': req.id,
            'request_number': req.request_number,
            'department': req.department,
            'area': req.area,
            'request_type': req.request_type,
            'is_incident': req.is_incident,
            'incident_id': req.incident_id,
            'client': req.project.client,
            # Fechas tipo date: enviar como YYYY-MM-DD sin conversión de timezone
            'acquisition_deadline': req.acquisition_deadline.strftime('%Y-%m-%d') if req.acquisition_deadline else None,
            'assembly_start_date': req.assembly_start_date.strftime('%Y-%m-%d') if req.assembly_start_date else None,
            'assembly_end_date': req.assembly_end_date.strftime('%Y-%m-%d') if req.assembly_end_date else None,
            'status': req.status,
            'notes': req.notes,
            # created_at es datetime (con hora): mandarlo en UTC con Z para que el frontend lo muestre correcto
            'created_at': req.created_at.strftime('%Y-%m-%dT%H:%M:%SZ') if req.created_at else None,
            'approved_at': req.approved_at.strftime('%Y-%m-%dT%H:%M:%SZ') if req.approved_at else None,
            'user': {
                'username': req.user.username,
                'email': req.user.email
            },
            'project': {
                'name': req.project.name,
                'fp_code': req.project.fp_code,
                'production_start': req.project.production_start.strftime('%Y-%m-%d') if req.project.production_start else None
            },
            'items': items_data
        }

        return jsonify({'success': True, 'request': request_data})

    except Exception as e:
        return jsonify({'success': False, 'message': f'Error al obtener detalles: {str(e)}'})


@app.route('/api/requests/export')
@login_required
def export_requests():
    """Exportar lista de requisiciones"""
    try:
        # Obtener filtros
        status_filter = request.args.get('status')
        department_filter = request.args.get('department')
        incident_filter = request.args.get('incident_filter')
        search_filter = request.args.get('search')

        # Construir consulta
        query = Request.query

        # Aplicar filtros de permisos
        if not current_user.role == 'admin':
            query = query.filter_by(user_id=current_user.id)

        if status_filter:
            query = query.filter_by(status=status_filter)
        if department_filter:
            query = query.filter_by(department=department_filter)
        if incident_filter == 'incident':
            query = query.filter_by(is_incident=True)
        elif incident_filter == 'normal':
            query = query.filter_by(is_incident=False)
        if search_filter:
            query = query.filter(
                db.or_(
                    Request.request_number.contains(search_filter),
                    Request.project.has(Project.name.contains(search_filter)),
                    Request.project.has(Project.fp_code.contains(search_filter))
                )
            )

        requests = query.order_by(Request.created_at.desc()).all()

        # Preparar datos para exportar
        export_data = []
        for req in requests:
            # Contar materiales
            total_materials = len(req.items)
            new_materials = len([item for item in req.items if item.is_new_material])
            return_materials = len([item for item in req.items if item.will_return])

            export_data.append({
                'No. Requisicion': req.request_number,
                'Solicitante': req.user.username,
                'Email': req.user.email,
                'Departamento': req.department,
                'Area': req.area or '',
                'Proyecto': req.project.name,
                'Codigo FP': req.project.fp_code,
                'Tipo Requisicion': req.request_type,
                'Es Incidencia': 'SÍ' if req.is_incident else 'NO',
                'ID Incidencia': req.incident_id or '',
                'Estado': req.status,
                'Total Materiales': total_materials,
                'Materiales Nuevos': new_materials,
                'Materiales con Retorno': return_materials,
                'Inicio Montaje': req.assembly_start_date.strftime('%d/%m/%Y') if req.assembly_start_date else '',
                'Fin Montaje': req.assembly_end_date.strftime('%d/%m/%Y') if req.assembly_end_date else '',
                'Fecha Creacion': req.created_at.strftime('%d/%m/%Y %H:%M'),
                'Fecha Aprobacion': req.approved_at.strftime('%d/%m/%Y %H:%M') if req.approved_at else '',
                'Fecha Entrega Proyecto': req.project.delivery_date.strftime('%d/%m/%Y'),
                'Notas': req.notes or ''
            })

        # Crear archivo Excel
        df = pd.DataFrame(export_data)
        timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
        filename = f'requisiciones_{timestamp}.xlsx'
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

        df.to_excel(filepath, index=False, sheet_name='Requisiciones')

        return send_file(filepath, as_attachment=True, download_name=filename)

    except Exception as e:
        return jsonify({'success': False, 'message': f'Error al exportar: {str(e)}'})

@app.route('/api/requests/export-selected')
@login_required
def export_selected_requests():
    """Exportar requisiciones seleccionadas"""
    try:
        ids_param = request.args.get('ids', '')
        if not ids_param:
             return jsonify({'success': False, 'message': 'No se seleccionaron requisiciones'}), 400
        
        ids_list = [int(id) for id in ids_param.split(',') if id.isdigit()]
        
        # Consultar requisiciones seleccionadas
        requests = Request.query.filter(Request.id.in_(ids_list)).order_by(Request.created_at.desc()).all()

        # Preparar datos para exportar
        export_data = []
        for req in requests:
            # Contar materiales
            total_materials = len(req.items)
            new_materials = len([item for item in req.items if item.is_new_material])
            return_materials = len([item for item in req.items if item.will_return])

            row = {
                'No. Requisicion': req.request_number,
                'Solicitante': req.user.username,
                'Email': req.user.email,
                'Departamento': req.department,
                'Area': req.area or '',
                'Proyecto': req.project.name,
                'Cliente': req.project.client or '',
                'Codigo FP': req.project.fp_code,
                'Tipo Requisicion': req.request_type,
                'Es Incidencia': 'SÍ' if req.is_incident else 'NO',
                'ID Incidencia': req.incident_id or '',
                'Estado': req.status,
                'Total Materiales': total_materials,
                'Materiales Nuevos': new_materials,
                'Materiales con Retorno': return_materials,
                'Fecha Solicitud': req.created_at.strftime('%d/%m/%Y %H:%M'),
                'Fecha Limite Adquisicion': req.acquisition_deadline.strftime('%d/%m/%Y') if req.acquisition_deadline else '',
                'Inicio Produccion': req.request_production_start_date.strftime('%d/%m/%Y') if hasattr(req, 'request_production_start_date') and req.request_production_start_date else (req.production_start_date.strftime('%d/%m/%Y') if hasattr(req, 'production_start_date') and req.production_start_date else ''),
                'Inicio Montaje': req.assembly_start_date.strftime('%d/%m/%Y') if req.assembly_start_date else '',
                'Fin Montaje': req.assembly_end_date.strftime('%d/%m/%Y') if req.assembly_end_date else '',
                'Fecha Aprobacion': req.approved_at.strftime('%d/%m/%Y %H:%M') if req.approved_at else '',
                'Fecha Entrega Proyecto': req.project.delivery_date.strftime('%d/%m/%Y'),
                'Notas': req.notes or ''
            }
            export_data.append(row)

        # Crear archivo Excel
        df = pd.DataFrame(export_data)
        
        # Asegurar directorio de uploads
        if not os.path.exists(app.config['UPLOAD_FOLDER']):
            os.makedirs(app.config['UPLOAD_FOLDER'])
            
        timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
        filename = f'requisiciones_seleccion_{timestamp}.xlsx'
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

        df.to_excel(filepath, index=False, sheet_name='Requisiciones')

        return send_file(filepath, as_attachment=True, download_name=filename)

    except Exception as e:
        print(traceback.format_exc())
        return jsonify({'success': False, 'message': f'Error al exportar: {str(e)}'})


@app.route('/requests/<int:request_id>/print')
@login_required
def print_request(request_id):
    """Vista de impresión para una requisición"""
    req = Request.query.get_or_404(request_id)
    
    # Verificar permisos (lectura)
    if not (current_user.role in ['admin', 'requisitador'] or
            current_user.is_leader or
            req.user_id == current_user.id):
        flash('No tiene permisos para ver esta requisición.', 'danger')
        return redirect(url_for('home'))

    return render_template('print_request.html', request=req, now=now_mx())


@app.route('/api/projects/<fp_code>/export-report')
@login_required
def export_project_report(fp_code):
    """Exportar reporte detallado de un proyecto"""
    try:
        project = Project.query.filter_by(fp_code=fp_code).first_or_404()

        # Obtener todas las requisiciones del proyecto
        project_requests = Request.query.filter_by(project_id=project.id).all()

        # Crear workbook con múltiples hojas
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment

        wb = Workbook()

        # Hoja 1: Resumen del proyecto
        ws_summary = wb.active
        ws_summary.title = "Resumen Proyecto"

        # Headers con estilo
        header_font = Font(bold=True, color="FFFFFF")
        header_fill = PatternFill(start_color="366092", end_color="366092", fill_type="solid")

        # Información del proyecto
        ws_summary['A1'] = "REPORTE DE PROYECTO"
        ws_summary['A1'].font = Font(bold=True, size=16)

        ws_summary['A3'] = "Código FP:"
        ws_summary['B3'] = project.fp_code
        ws_summary['A4'] = "Nombre:"
        ws_summary['B4'] = project.name
        ws_summary['A5'] = "Fecha Entrega:"
        ws_summary['B5'] = project.delivery_date.strftime('%d/%m/%Y') if project.delivery_date else '-'
        ws_summary['A6'] = "Inicio Producción:"
        ws_summary['B6'] = project.production_start.strftime('%d/%m/%Y') if project.production_start else '-'
        ws_summary['A7'] = "Fecha Montaje:"
        ws_summary['B7'] = project.assembly_date.strftime('%d/%m/%Y') if project.assembly_date else '-'

        # Estadísticas
        total_requests = len(project_requests)
        pending_requests = len([r for r in project_requests if r.status == 'pendiente'])
        completed_requests = len([r for r in project_requests if r.status == 'completada'])
        incident_requests = len([r for r in project_requests if r.is_incident])

        ws_summary['A9'] = "ESTADÍSTICAS:"
        ws_summary['A9'].font = Font(bold=True)
        ws_summary['A10'] = "Total Requisiciones:"
        ws_summary['B10'] = total_requests
        ws_summary['A11'] = "Pendientes:"
        ws_summary['B11'] = pending_requests
        ws_summary['A12'] = "Completadas:"
        ws_summary['B12'] = completed_requests
        ws_summary['A13'] = "Por Incidencia:"
        ws_summary['B13'] = incident_requests

        # Hoja 2: Lista de requisiciones
        ws_requests = wb.create_sheet("Requisiciones")

        req_headers = [
            "No. Requisición", "Solicitante", "Departamento", "Área",
            "Tipo", "Estado", "Es Incidencia", "ID Incidencia",
            "Materiales", "Fecha Creación", "Notas"
        ]

        for col, header in enumerate(req_headers, 1):
            cell = ws_requests.cell(row=1, column=col, value=header)
            cell.font = header_font
            cell.fill = header_fill

        for row, req in enumerate(project_requests, 2):
            ws_requests.cell(row=row, column=1, value=req.request_number)
            ws_requests.cell(row=row, column=2, value=req.user.username)
            ws_requests.cell(row=row, column=3, value=req.department)
            ws_requests.cell(row=row, column=4, value=req.area or '')
            ws_requests.cell(row=row, column=5, value=req.request_type)
            ws_requests.cell(row=row, column=6, value=req.status)
            ws_requests.cell(row=row, column=7, value='SÍ' if req.is_incident else 'NO')
            ws_requests.cell(row=row, column=8, value=req.incident_id or '')
            ws_requests.cell(row=row, column=9, value=len(req.items))
            ws_requests.cell(row=row, column=10, value=req.created_at.strftime('%d/%m/%Y'))
            ws_requests.cell(row=row, column=11, value=req.notes or '')

        # Hoja 3: Consolidado de materiales
        ws_materials = wb.create_sheet("Materiales Consolidado")

        # Misma fuente que el resumen en pantalla (salidas reales por área).
        report = read_project_report(db.engine, project.fp_code)
        mat_headers = ["Área", "Material", "Categoría", "Unidad", "Total Solicitado",
                       "Total Entregado", "Pendiente"]
        for col, header in enumerate(mat_headers, 1):
            cell = ws_materials.cell(row=1, column=col, value=header)
            cell.font = header_font
            cell.fill = header_fill
        for row, material in enumerate(report['materials'], 2):
            values = [material['area'], material.get('name'), material.get('category'),
                      material.get('unit'), material['quantity_requested'],
                      material['quantity_delivered'], material['quantity_pending']]
            for col, value in enumerate(values, 1):
                cell = ws_materials.cell(row=row, column=col, value=value)
                if isinstance(value, str):
                    cell.data_type = 's'

        # Ajustar ancho de columnas
        for ws in [ws_summary, ws_requests, ws_materials]:
            for column in ws.columns:
                max_length = 0
                column_letter = column[0].column_letter
                for cell in column:
                    try:
                        if len(str(cell.value)) > max_length:
                            max_length = len(str(cell.value))
                    except:
                        pass
                adjusted_width = min(max_length + 2, 50)
                ws.column_dimensions[column_letter].width = adjusted_width

        # Guardar archivo
        timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
        filename = f'proyecto_{fp_code}_{timestamp}.xlsx'
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

        wb.save(filepath)

        return send_file(filepath, as_attachment=True, download_name=filename)

    except Exception as e:
        return jsonify({'success': False, 'message': f'Error al exportar reporte: {str(e)}'})

@app.route('/api/projects/<int:project_id>/generate-summary', methods=['POST'])
@login_required
def generate_project_summary(project_id):
    """Generar resumen actualizado de un proyecto"""
    try:
        project = Project.query.get_or_404(project_id)

        # Obtener o crear resumen
        summary = ProjectSummary.query.filter_by(project_id=project_id).first()
        if not summary:
            summary = ProjectSummary(project_id=project_id)
            db.session.add(summary)

        # Calcular estadísticas
        project_requests = Request.query.filter_by(project_id=project_id).all()

        total_requests = len(project_requests)
        total_materials = sum(len(req.items) for req in project_requests)

        # Calcular costo total estimado
        total_cost = 0
        for req in project_requests:
            for item in req.items:
                if item.material and item.material.unit_cost:
                    total_cost += item.quantity_requested * item.material.unit_cost

        # Actualizar resumen
        summary.total_requests = total_requests
        summary.total_materials = total_materials
        summary.total_cost = total_cost
        summary.last_updated = now_mx()

        db.session.commit()

        return jsonify({
            'success': True,
            'message': 'Resumen del proyecto actualizado',
            'summary': {
                'total_requests': total_requests,
                'total_materials': total_materials,
                'total_cost': total_cost,
                'last_updated': summary.last_updated.isoformat()
            }
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al generar resumen: {str(e)}'})



@app.route('/requests/<int:id>/edit')
@login_required
def edit_request(id):
    req = Request.query.get_or_404(id)

    # Qué se puede hacer depende del rol, de quién creó la requisición y de si
    # sigue abierta la ventana de REQUEST_EDIT_WINDOW_MINUTES (ver
    # request_permissions). La página se abre a quien tenga alguna acción y
    # solo muestra los controles que le corresponden.
    perms = request_permissions(req, current_user)
    if not perms['access']:
        flash('Solo el autor de la requisición, un almacenista o un administrador puede abrirla.', 'warning')
        return redirect(url_for('requests'))

    materials = Material.query.filter_by(is_active=True).order_by(Material.name).all()
    # Usar 'requisition' en vez de 'request' para no sobrescribir el request de Flask
    return render_template('edit_request.html', requisition=req, materials=materials, perms=perms,
                           edit_seconds_left=perms['seconds_left'],
                           edit_window_minutes=REQUEST_EDIT_WINDOW_MINUTES)


@app.route('/api/request/<int:id>/edit-window')
@login_required
def api_request_edit_window(id):
    """Cuánto le queda a la ventana de edición libre de una requisición."""
    req = Request.query.get_or_404(id)
    perms = request_permissions(req, current_user)
    return jsonify({
        'success': True,
        'can_edit': perms['full_edit'],
        'permissions': perms,
        'seconds_left': perms['seconds_left'],
        'window_minutes': REQUEST_EDIT_WINDOW_MINUTES,
    })


# ===== ENDPOINTS PARA MANEJO DE REQUISICIONES =====

@app.route('/api/request/<int:request_id>/request-cancellation', methods=['POST'])
@login_required
def request_cancellation(request_id):
    """El requisitador autor pide cancelar su requisición; la autoriza almacén/admin."""
    req = Request.query.get_or_404(request_id)
    denegado = deny_unless(req, 'request_cancellation')
    if denegado:
        return denegado
    try:
        req.cancellation_requested = True
        req.cancellation_requested_by = current_user.id
        req.cancellation_requested_at = now_mx()
        log_change('request', req.id, 'UPDATE', {'cancellation_requested': (False, True)},
                   notes=f'RQ{req.request_number}: cancelación solicitada por el autor')
        fp_code = req.project.fp_code if req.project else ''
        create_system_alert(
            alert_type='cancelacion_solicitada',
            message=f'{current_user.username} ha solicitado la cancelacion de la RQ{req.request_number} del FP{fp_code}',
            severity='danger',
            target_user_id=None,
            request_id=req.id
        )
        db.session.commit()
        return jsonify({'success': True, 'message': 'Solicitud de cancelación enviada a almacén'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/request/<int:request_id>/confirm-cancellation', methods=['POST'])
@login_required
def confirm_cancellation(request_id):
    """Almacén/admin autoriza la cancelación que pidió el requisitador autor."""
    req = Request.query.get_or_404(request_id)
    denegado = deny_unless(req, 'authorize_cancellation')
    if denegado:
        return denegado
    try:
        cancel_requisition(req, current_user, 'cancelación autorizada por almacén')
        create_system_alert(
            alert_type='cancelacion_autorizada',
            message=f'{current_user.username} autorizó la cancelación de tu RQ{req.request_number}',
            severity='info',
            target_user_id=req.user_id,
            request_id=req.id
        )
        db.session.commit()
        return jsonify({'success': True, 'message': 'Requisición cancelada'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/request/<int:request_id>/cancel', methods=['POST'])
@login_required
def cancel_request_directly(request_id):
    """Almacén/admin cancela directamente una requisición creada por almacén/admin."""
    req = Request.query.get_or_404(request_id)
    denegado = deny_unless(req, 'cancel_directly')
    if denegado:
        return denegado
    try:
        cancel_requisition(req, current_user, f'cancelada directamente por {current_user.username}')
        db.session.commit()
        return jsonify({'success': True, 'message': 'Requisición cancelada'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/request/<int:request_id>/update-dates', methods=['POST'])
@login_required
def update_request_dates(request_id):
    """Actualizar fechas de la requisición"""
    req = Request.query.get_or_404(request_id)
    
    # Las fechas son parte de "modificar libremente toda la requisición".
    denegado = deny_unless(req, 'full_edit')
    if denegado:
        return denegado

    try:
        data = request.form
        anterior_adq = req.acquisition_deadline
        if 'acquisition_deadline' in data:
            val = data['acquisition_deadline']
            req.acquisition_deadline = datetime.strptime(val, '%Y-%m-%d').date() if val else None
        if 'production_start_date' in data:
            val = data['production_start_date']
            req.production_start_date = datetime.strptime(val, '%Y-%m-%d').date() if val else None
        if 'assembly_start_date' in data:
            val = data['assembly_start_date']
            req.assembly_start_date = datetime.strptime(val, '%Y-%m-%d').date() if val else None
        if 'assembly_end_date' in data:
            val = data['assembly_end_date']
            req.assembly_end_date = datetime.strptime(val, '%Y-%m-%d').date() if val else None

        # Las compras pendientes de esta requisición heredan la nueva fecha límite,
        # salvo que compras ya les haya puesto una propia.
        if req.acquisition_deadline != anterior_adq:
            for compra in PurchaseRequest.query.filter_by(request_id=req.id).all():
                if not compra.is_closed and (compra.deadline is None or compra.deadline == anterior_adq):
                    compra.deadline = req.acquisition_deadline

        db.session.commit()
        return jsonify({'success': True, 'message': 'Fechas actualizadas correctamente'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/request/<int:id>/update-notes', methods=['POST'])
@login_required
def api_update_request_notes(id):
    """Actualizar notas de una requisición"""
    try:
        req = Request.query.get_or_404(id)
        denegado = deny_unless(req, 'notes')
        if denegado:
            return denegado
        req.notes = request.form.get('notes', '').strip()
        db.session.commit()
        return jsonify({'success': True, 'message': 'Notas actualizadas'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


# ===== VENTANA DE EDICIÓN LIBRE DE UNA REQUISICIÓN =====

# Minutos tras crear una requisición durante los que se puede editar por completo
# (materiales, área, fechas, proyecto y cantidades). Pasado ese plazo el cambio
# tiene que proponerse con ItemChangeRequest y aprobarlo el autor.
REQUEST_EDIT_WINDOW_MINUTES = 15


def request_edit_seconds_left(req):
    """Segundos que faltan para que se cierre la edición libre. 0 = ya cerró."""
    if not req or not req.created_at:
        return 0
    if req.status in ('cancelada', 'completada'):
        return 0
    limite = req.created_at + timedelta(minutes=REQUEST_EDIT_WINDOW_MINUTES)
    return max(0, int((limite - now_mx()).total_seconds()))


def request_is_freely_editable(req):
    """¿Sigue abierta la ventana de edición libre?"""
    return request_edit_seconds_left(req) > 0


STAFF_ROLES = ('admin', 'almacenista')

# Acciones posibles sobre una requisición; request_permissions dice cuáles aplican.
REQUEST_ACTIONS = (
    'full_edit',               # modificar libremente: proyecto, depto, fechas, agregar/quitar materiales
    'notes',                   # notas de la requisición y de sus materiales
    'increase_qty', 'decrease_qty',
    'cancel_item',             # cancelar un material
    'swap_direct',             # intercambiar un material por otro, sin autorización
    'suggest_swap',            # almacén sugiere un intercambio que autoriza el autor
    'accept_swap',             # el autor autoriza la sugerencia de almacén
    'request_cancellation',    # el autor pide cancelar la requisición
    'cancel_directly',         # cancelar la requisición sin solicitud previa
    'authorize_cancellation',  # almacén autoriza la cancelación que pidió el autor
    'review_stock',            # analizar contra stock: qué se abastece y qué se compra
    'supply',                  # completar el abastecimiento con lo que llega de compras
)

PERMISSION_DENIED_MESSAGES = {
    'full_edit': 'No puedes modificar libremente esta requisición.',
    'notes': 'No puedes cambiar las notas de esta requisición.',
    'increase_qty': 'No puedes aumentar la cantidad de este material.',
    'decrease_qty': 'No puedes reducir la cantidad de este material.',
    'cancel_item': 'No puedes cancelar materiales de esta requisición.',
    'swap_direct': 'No puedes intercambiar materiales de esta requisición.',
    'suggest_swap': 'Solo almacén o administración puede sugerir cambios en requisiciones de un requisitador.',
    'accept_swap': 'Solo el autor de la requisición puede autorizar el cambio sugerido.',
    'request_cancellation': 'No puedes solicitar la cancelación de esta requisición.',
    'cancel_directly': 'No puedes cancelar directamente esta requisición.',
    'authorize_cancellation': 'No puedes autorizar la cancelación de esta requisición.',
    'review_stock': 'Solo almacén o administración puede revisar el stock.',
    'supply': 'Solo almacén o administración puede registrar el abastecimiento.',
}


def request_permissions(req, user):
    """Qué puede hacer `user` sobre `req`. Devuelve un dict con REQUEST_ACTIONS en
    True/False más contexto (mode, in_window, seconds_left, closed).

    Reglas (la ventana es de REQUEST_EDIT_WINDOW_MINUTES desde que se creó):
    - Requisitador autor
        · dentro de la ventana: edición libre (notas, subir/bajar cantidad, cancelar
          o intercambiar materiales), pedir la cancelación y autorizar sugerencias
          de almacén;
        · fuera de ella: notas, solo bajar cantidad, pedir la cancelación y
          autorizar sugerencias de almacén.
    - Almacén/admin en una requisición cuyo autor es almacén/admin: edición libre
      sin límite de tiempo, cancelarla directamente, revisar stock y abastecer.
    - Almacén/admin en una requisición cuyo autor es requisitador: sugerir
      intercambios, notas, autorizar la cancelación solicitada, revisar stock y
      abastecer (igual dentro y fuera de la ventana).
    - Cancelada o completada: solo lectura.
    """
    perms = dict.fromkeys(REQUEST_ACTIONS, False)
    es_staff = user.role in STAFF_ROLES
    autor_staff = bool(req.user and req.user.role in STAFF_ROLES)
    if es_staff:
        modo = 'staff_own' if autor_staff else 'staff_review'
    elif req.user_id == user.id:
        modo = 'author'
    else:
        modo = 'none'

    en_ventana = request_is_freely_editable(req)
    cerrada = req.status in ('cancelada', 'completada')
    # Una requisición en entrega ya salió del almacén: no se cancela.
    cancelable = req.status not in ('cancelada', 'completada', 'en_entrega')
    perms.update(mode=modo, access=modo != 'none', closed=cerrada, in_window=en_ventana,
                 seconds_left=request_edit_seconds_left(req), author_is_staff=autor_staff)

    if modo == 'none' or cerrada:
        return perms
    if modo == 'staff_own':
        perms.update(full_edit=True, notes=True, increase_qty=True, decrease_qty=True,
                     cancel_item=True, swap_direct=True, cancel_directly=cancelable,
                     review_stock=True, supply=True)
    elif modo == 'staff_review':
        perms.update(suggest_swap=True, notes=True, review_stock=True, supply=True,
                     authorize_cancellation=cancelable and bool(req.cancellation_requested))
    else:
        perms.update(notes=True, decrease_qty=True, accept_swap=True,
                     request_cancellation=cancelable and not req.cancellation_requested)
        if en_ventana:
            perms.update(full_edit=True, increase_qty=True, cancel_item=True, swap_direct=True)
    return perms


def deny_unless(req, *acciones):
    """None si current_user puede hacer alguna de `acciones` en `req`; si no, la
    respuesta JSON 403 lista para devolver."""
    perms = request_permissions(req, current_user)
    if any(perms.get(a) for a in acciones):
        return None
    if perms['closed']:
        motivo = f'La requisición está {req.status} y ya no puede modificarse.'
    elif perms['mode'] == 'author' and not perms['in_window'] and \
            any(a in ('full_edit', 'increase_qty', 'cancel_item', 'swap_direct') for a in acciones):
        motivo = (f'Pasados los {REQUEST_EDIT_WINDOW_MINUTES} minutos de edición libre ya solo puedes cambiar '
                  'notas, reducir cantidades, solicitar la cancelación o autorizar cambios sugeridos por almacén.')
    else:
        motivo = PERMISSION_DENIED_MESSAGES.get(acciones[0], 'No tienes permiso para esta acción.')
    return jsonify({'success': False, 'message': motivo}), 403


def item_lock_reason(item):
    """Motivo por el que un material ya no admite cambios de cantidad, intercambio
    o cancelación; None si se puede modificar."""
    if item.item_status == 'cancelado':
        return 'Ese material está cancelado.'
    if item.item_status == 'entregado' or (item.quantity_delivered or 0) > 0:
        return 'Ese material ya se entregó (total o parcialmente) y no puede modificarse.'
    return None


def retire_pending_change_requests(item, nota, excepto_id=None):
    """Las sugerencias pendientes de un material dejan de aplicar cuando éste cambia."""
    for cambio in ItemChangeRequest.query.filter_by(request_item_id=item.id, status='pendiente').all():
        if cambio.id == excepto_id:
            continue
        cambio.status = 'rechazado'
        cambio.resolved_at = now_mx()
        cambio.response_notes = nota


def apply_item_swap(item, material, quantity=None, user=None, excepto_cambio_id=None):
    """Cambia el material de un renglón SIN borrar el registro de request_item.

    El análisis contra stock deja de aplicar: el renglón regresa a 'pendiente'
    con quantity_supplied en 0 (si estaba abastecido o pendiente de compra) y se
    borran las compras que se hubieran solicitado para él. Devuelve un resumen
    para la bitácora y los mensajes.
    """
    anterior = item.material.name if item.material else (item.new_material_name or 'material')
    estado_anterior = item.item_status
    surtido_anterior = item.quantity_supplied or 0

    item.material_id = material.id
    item.is_new_material = False
    item.new_material_code = None
    item.new_material_name = None
    item.new_material_unit = None
    item.new_material_category = None
    if quantity and quantity > 0:
        item.quantity_requested = quantity

    compras = PurchaseRequest.query.filter_by(request_item_id=item.id).all()
    compras_borradas = [{'folio': c.request_number, 'cantidad': c.quantity,
                         'estado': c.status_ref.name if c.status_ref else c.status} for c in compras]
    for compra in compras:
        db.session.delete(compra)
    item.quantity_to_purchase = 0
    item.quantity_supplied = 0
    item.item_status = 'pendiente'

    retire_pending_change_requests(item, f'Sin efecto: el material cambió a {material.name}.',
                                   excepto_id=excepto_cambio_id)
    recalculate_request_status(item.request)
    return {
        'anterior': anterior, 'nuevo': material.name,
        'estado_anterior': estado_anterior, 'surtido_anterior': surtido_anterior,
        'compras_borradas': compras_borradas,
    }


def log_item_swap(item, resumen, origen):
    """Bitácora de un intercambio, incluidas las compras borradas."""
    req_num = item.request.request_number if item.request else ''
    cambios = {'material': (resumen['anterior'], resumen['nuevo'])}
    if resumen['estado_anterior'] != 'pendiente':
        cambios['item_status'] = (resumen['estado_anterior'], 'pendiente')
    if resumen['surtido_anterior']:
        cambios['quantity_supplied'] = (resumen['surtido_anterior'], 0)
    log_change('request_item', item.id, 'UPDATE', cambios, notes=f'RQ{req_num}: {origen}')
    for compra in resumen['compras_borradas']:
        log_change('purchase_request', item.id, 'DELETE', {},
                   notes=(f"RQ{req_num}: compra {compra['folio']} ({compra['cantidad']:g}, {compra['estado']}) "
                          f"borrada por intercambio de {resumen['anterior']} a {resumen['nuevo']}"))


def cancel_requisition(req, user, motivo):
    """Cancela una requisición y sus materiales que aún no se abastecen ni entregan."""
    req.status = 'cancelada'
    req.cancellation_requested = False
    for item in req.items:
        if item.item_status not in ('abastecido', 'entregado'):
            item.item_status = 'cancelado'
            retire_pending_change_requests(item, 'Sin efecto: la requisición se canceló.')
    log_change('request', req.id, 'UPDATE', {'status': ('activa', 'cancelada')},
               notes=f'RQ{req.request_number}: {motivo}')


def fp_exit_limit_enforced():
    """¿Se aplica el tope de sp_resumen_fp a una salida contra requisición?

    No se aplica si la validación de stock está apagada ("Stock: Libre", que
    permite sacar aunque el stock quede negativo) ni si las salidas libres están
    habilitadas: ambos toggles existen justamente para poder sacar material sin
    las restricciones de la requisición. Antes el tope se aplicaba siempre y
    dejaba el máximo en 0 para todo lo que el procedimiento no listara.
    """
    return get_stock_check_enabled() and not get_free_exit_enabled()


def fp_exit_limit(fp_code, material):
    """Máximo que sp_resumen_fp autoriza sacar de un material para un FP.

    Devuelve None si el procedimiento no expone ese tercer result set, para que
    quien llame conserve su cálculo anterior.
    """
    if not fp_code or not material:
        return None
    try:
        indices, _ = read_fp_availability(db.engine, fp_code)
    except Exception:
        app.logger.exception('No se pudo leer el tope de salida de %s con sp_resumen_fp', fp_code)
        return None
    if not (indices['by_id'] or indices['by_code'] or indices['by_name']):
        return None
    for clave, mapa in ((material.id, indices['by_id']),
                        (str(material.code or '').strip().casefold(), indices['by_code']),
                        (str(material.name or '').strip().casefold(), indices['by_name'])):
        if clave not in (None, '') and clave in mapa:
            return max(0.0, round(float(mapa[clave]), 4))
    # El procedimiento no lo lista: nada autorizado para salir.
    return 0.0


# ===== COMPRAS =====

def default_purchase_status():
    """Estado inicial del catálogo para una compra nueva."""
    return (PurchaseStatus.query.filter_by(is_active=True)
            .order_by(PurchaseStatus.sort_order.asc(), PurchaseStatus.id.asc()).first())


def next_purchase_number():
    """Folio de compra consecutivo por día: CMP-AAMMDD-NNNN."""
    prefijo = f"CMP-{now_mx().strftime('%y%m%d')}-"
    ultimo = (PurchaseRequest.query
              .filter(PurchaseRequest.request_number.like(f'{prefijo}%'))
              .order_by(PurchaseRequest.request_number.desc()).first())
    consecutivo = 1
    if ultimo:
        try:
            consecutivo = int(ultimo.request_number.rsplit('-', 1)[1]) + 1
        except (ValueError, IndexError):
            consecutivo = PurchaseRequest.query.count() + 1
    return f"{prefijo}{consecutivo:04d}"


def sync_item_purchase(item, quantity, deadline=None, user=None):
    """Crea, actualiza o borra la compra pendiente de un renglón de requisición.

    Sustituye a escribir request_item.quantity_to_purchase: la cantidad a comprar
    vive en purchase_request, con su fecha límite y su estado.
    Devuelve la PurchaseRequest resultante, o None si no hay nada que comprar.
    """
    quantity = round(float(quantity or 0), 4)
    compra = PurchaseRequest.query.filter_by(request_item_id=item.id).first()

    # sp_resumen_fp sigue leyendo request_item.quantity_to_purchase, así que la
    # columna se conserva como espejo de lo que falta por comprar. La fuente de
    # verdad es purchase_request; esto solo evita que el procedimiento quede
    # con datos viejos.
    item.quantity_to_purchase = quantity

    if quantity <= 0:
        # Ya no hay nada que comprar: solo se descarta si compras no la movió.
        if compra and not compra.is_closed:
            db.session.delete(compra)
        return None

    if compra:
        compra.quantity = quantity
        if deadline is not None:
            compra.deadline = deadline
        return compra

    estado = default_purchase_status()
    compra = PurchaseRequest(
        request_number=next_purchase_number(),
        material_id=item.material_id,
        quantity=quantity,
        requested_by=(user.id if user else item.request.user_id),
        status='pendiente',
        status_id=estado.id if estado else None,
        request_id=item.request_id,
        request_item_id=item.id,
        deadline=deadline if deadline is not None else item.request.acquisition_deadline,
        notes=f'Generada por análisis vs stock de RQ{item.request.request_number}',
    )
    db.session.add(compra)
    return compra


def item_pending_purchase(item):
    """Cuánto falta por comprar de un renglón, según purchase_request."""
    return round(sum(
        (c.quantity or 0) for c in PurchaseRequest.query.filter_by(request_item_id=item.id).all()
        if not c.is_closed
    ), 4)


def recalculate_request_status(req):
    """Recalcula el estado de una requisición basado en sus items"""
    if req.status == 'cancelada':
        return  # No cambiar si está cancelada

    items = [i for i in req.items if i.item_status != 'cancelado']

    if not items:
        return

    statuses = [i.item_status for i in items]

    # Verificar retornos pendientes
    today = now_mx().date()
    for item in items:
        if item.will_return and item.return_expected_date:
            if today > item.return_expected_date and not item.actual_return_date:
                if item.item_status != 'pendiente_retorno':  # Solo generar alerta si cambia de estado
                    item.item_status = 'pendiente_retorno'
                    # === ALERTA: Retorno pendiente (para el autor de la requisición) ===
                    mat_name = item.material.name if item.material else item.new_material_name or 'Desconocido'
                    fp_code = req.project.fp_code if req.project else ''
                    create_system_alert(
                        alert_type='retorno_pendiente',
                        message=f'Aun no se ha registrado retorno de material {mat_name}, de RQ{req.request_number} para el FP{fp_code}.',
                        severity='warning',
                        target_user_id=req.user_id,
                        request_id=req.id
                    )

    # Recargar estados después de verificar retornos
    statuses = [i.item_status for i in items]

    old_status = req.status

    # Priority 1: pendiente_compra (highest priority per requirements)
    if 'pendiente_compra' in statuses:
        req.status = 'pendiente_compra'
    # Priority 2: pendiente_retorno
    elif 'pendiente_retorno' in statuses:
        req.status = 'pendiente_retorno'
    elif all(s == 'abastecido' for s in statuses):
        # Verificar si es día de entrega
        if req.acquisition_deadline and today >= req.acquisition_deadline:
            req.status = 'en_entrega'
        else:
            req.status = 'abastecido'
            # === ALERTA: Requisición completamente abastecida (para el autor) ===
            if old_status != 'abastecido':
                create_system_alert(
                    alert_type='requisicion_abastecida',
                    message=f'RQ{req.request_number} ha sido completamente abastecida',
                    severity='success',
                    target_user_id=req.user_id,
                    request_id=req.id
                )
    elif any(s == 'pendiente' for s in statuses):
        req.status = 'pendiente'


# ===== ENDPOINTS PARA ITEMS DE REQUISICIÓN =====

@app.route('/api/request-item/<int:id>/update-notes', methods=['POST'])
@login_required
def api_update_item_notes(id):
    """Actualizar notas de un item"""
    try:
        item = RequestItem.query.get_or_404(id)
        denegado = deny_unless(item.request, 'notes')
        if denegado:
            return denegado
        item.item_notes = request.form.get('notes', '').strip()
        db.session.commit()
        return jsonify({'success': True, 'message': 'Notas actualizadas'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/request-item/<int:id>/update-quantity', methods=['POST'])
@login_required
def api_update_item_quantity(id):
    """Aumentar o reducir la cantidad de un material, según request_permissions.

    Si el material ya se había analizado contra stock se ajusta lo abastecido y la
    compra pendiente; si se aumenta un material ya abastecido regresa a 'pendiente'
    para que almacén lo vuelva a analizar.
    """
    try:
        item = RequestItem.query.get_or_404(id)
        req = item.request
        bloqueo = item_lock_reason(item)
        if bloqueo:
            return jsonify({'success': False, 'message': bloqueo}), 400

        new_qty = request.form.get('quantity', type=float) or 0
        if new_qty <= 0:
            return jsonify({'success': False, 'message': 'La cantidad debe ser mayor a 0'}), 400
        anterior = item.quantity_requested
        if abs(new_qty - anterior) < 1e-9:
            return jsonify({'success': True, 'message': 'Sin cambios'})

        denegado = deny_unless(req, 'increase_qty' if new_qty > anterior else 'decrease_qty')
        if denegado:
            return denegado

        estado_anterior = item.item_status
        surtido = item.quantity_supplied or 0
        item.quantity_requested = new_qty
        if item.item_status == 'pendiente_compra':
            surtido = min(surtido, new_qty)
            item.quantity_supplied = surtido
            falta = max(0, new_qty - surtido)
            sync_item_purchase(item, falta, user=current_user)
            if falta <= 0:
                item.item_status = 'abastecido'
        elif item.item_status == 'abastecido':
            if new_qty < anterior:
                item.quantity_supplied = min(surtido, new_qty)
            else:
                # Hace falta más de lo que ya se abasteció: almacén vuelve a analizarlo.
                item.quantity_supplied = 0
                item.item_status = 'pendiente'
                sync_item_purchase(item, 0, user=current_user)
        recalculate_request_status(req)

        log_change('request_item', item.id, 'UPDATE', {
            'quantity_requested': (anterior, new_qty),
            'item_status': (estado_anterior, item.item_status),
        }, notes=f'RQ{req.request_number}: cantidad modificada')
        db.session.commit()
        return jsonify({'success': True, 'message': 'Cantidad actualizada'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/request-item/<int:id>/update-material', methods=['POST'])
@login_required
def api_update_item_material(id):
    """Intercambiar el material de un renglón directamente (sin autorización).

    Lo puede hacer el requisitador autor dentro de la ventana de edición libre, y
    almacén/admin en las requisiciones que creó almacén/admin. El registro de
    request_item se conserva; ver apply_item_swap.
    """
    item = RequestItem.query.get_or_404(id)
    denegado = deny_unless(item.request, 'swap_direct')
    if denegado:
        return denegado
    bloqueo = item_lock_reason(item)
    if bloqueo:
        return jsonify({'success': False, 'message': bloqueo}), 400

    material = Material.query.get(request.form.get('material_id', type=int) or 0)
    if not material:
        return jsonify({'success': False, 'message': 'Material no encontrado'}), 400
    if material.id == item.material_id:
        return jsonify({'success': False, 'message': 'Es el mismo material que ya tiene el renglón'}), 400

    resumen = apply_item_swap(item, material, request.form.get('quantity', type=float), user=current_user)
    log_item_swap(item, resumen, 'material intercambiado directamente')
    db.session.commit()
    extra = ' Se borró la compra solicitada.' if resumen['compras_borradas'] else ''
    return jsonify({'success': True, 'message': f'Material cambiado a {material.name}.{extra}'})


@app.route('/api/request/<int:id>/items', methods=['POST'])
@login_required
def api_add_request_item(id):
    """Agregar un material a la requisición (edición libre)."""
    req = Request.query.get_or_404(id)
    denegado = deny_unless(req, 'full_edit')
    if denegado:
        return denegado

    material = Material.query.get(request.form.get('material_id', type=int) or 0)
    if not material:
        return jsonify({'success': False, 'message': 'Material no encontrado'}), 400
    cantidad = request.form.get('quantity', type=float) or 0
    if cantidad <= 0:
        return jsonify({'success': False, 'message': 'La cantidad debe ser mayor a 0'}), 400

    item = RequestItem(
        request_id=req.id,
        material_id=material.id,
        quantity_requested=cantidad,
        item_type=(request.form.get('item_type') or 'nuevo'),
        will_return=request.form.get('will_return') in ('1', 'true', 'on'),
        item_status='pendiente',
        item_notes=(request.form.get('notes') or '').strip() or None,
    )
    db.session.add(item)
    recalculate_request_status(req)
    db.session.flush()
    log_change('request_item', item.id, 'CREATE', {},
               notes=f'RQ{req.request_number}: {material.name} agregado en edición libre')
    db.session.commit()
    return jsonify({'success': True, 'message': f'{material.name} agregado', 'item_id': item.id})


@app.route('/api/request-item/<int:id>', methods=['DELETE'])
@login_required
def api_delete_request_item(id):
    """Quitar un material de la requisición (edición libre)."""
    item = RequestItem.query.get_or_404(id)
    req = item.request
    denegado = deny_unless(req, 'full_edit')
    if denegado:
        return denegado
    if (item.quantity_delivered or 0) > 0 or item.item_status == 'entregado':
        return jsonify({'success': False, 'message': 'Ese material ya se entregó; no se puede quitar.'}), 400

    if len(req.items) <= 1:
        return jsonify({'success': False, 'message': 'La requisición debe conservar al menos un material. '
                                                     'Si ya no aplica, cancela la requisición completa.'}), 400

    nombre = item.material.name if item.material else (item.new_material_name or 'material')
    sync_item_purchase(item, 0, user=current_user)
    ItemChangeRequest.query.filter_by(request_item_id=item.id).delete()
    db.session.delete(item)
    recalculate_request_status(req)
    log_change('request_item', id, 'DELETE', {},
               notes=f'RQ{req.request_number}: {nombre} eliminado en edición libre')
    db.session.commit()
    return jsonify({'success': True, 'message': f'{nombre} eliminado de la requisición'})


@app.route('/api/request/<int:id>/update-core', methods=['POST'])
@login_required
def api_update_request_core(id):
    """Cambiar proyecto y departamento (edición libre).

    El área se mantiene igual al departamento: en esta app son el mismo dato y
    tener dos campos abiertos solo los dejaba discrepar.
    """
    req = Request.query.get_or_404(id)
    denegado = deny_unless(req, 'full_edit')
    if denegado:
        return denegado

    cambios = {}

    # El proyecto se elige de un buscador, así que llega su id. Se acepta el
    # fp_code como respaldo, pero nunca se crea un proyecto desde aquí.
    project_id = request.form.get('project_id', type=int)
    fp_code = (request.form.get('fp_code') or '').strip()
    proyecto = None
    if project_id:
        proyecto = Project.query.get(project_id)
        if not proyecto:
            return jsonify({'success': False, 'message': 'El proyecto seleccionado ya no existe'}), 400
    elif fp_code:
        proyecto = Project.query.filter_by(fp_code=fp_code).first()
        if not proyecto:
            return jsonify({'success': False, 'message':
                            f'No existe el proyecto {fp_code}. Elígelo de la lista de búsqueda.'}), 400

    if proyecto and proyecto.id != req.project_id:
        anterior = req.project.fp_code if req.project else '—'
        cambios['proyecto'] = (anterior, proyecto.fp_code)
        req.project_id = proyecto.id

    departamento = (request.form.get('department') or '').strip()
    if departamento and departamento != (req.department or ''):
        cambios['department'] = (req.department or '—', departamento)
        req.department = departamento

    # 'area' y 'department' son lo mismo en la práctica: el formulario ya solo
    # pide departamento y aquí se mantienen en sincronía, de paso para que
    # sp_resumen_fp —que agrupa por request.area— no vea el campo vacío.
    if req.department and req.area != req.department:
        cambios['area'] = (req.area or '—', req.department)
        req.area = req.department

    if not cambios:
        return jsonify({'success': True, 'message': 'Sin cambios que guardar'})

    log_change('request', req.id, 'UPDATE', cambios,
               notes=f'RQ{req.request_number}: datos generales editados')
    db.session.commit()
    return jsonify({'success': True, 'message': 'Requisición actualizada',
                    'changed': list(cambios.keys())})


@app.route('/api/request-item/<int:id>/analyze-stock', methods=['POST'])
@login_required
def api_analyze_item_stock(id):
    """Analizar item contra stock y definir cantidades"""
    try:
        item = RequestItem.query.get_or_404(id)

        denegado = deny_unless(item.request, 'review_stock')
        if denegado:
            return denegado

        if item.item_status != 'pendiente':
            return jsonify({'success': False, 'message': 'Item ya fue procesado'})

        quantity_to_purchase = float(request.form.get('quantity_to_purchase', 0))

        # Validar
        requested = item.quantity_requested
        supplied = requested - quantity_to_purchase

        if quantity_to_purchase < 0:
            return jsonify({'success': False, 'message': 'Cantidad a comprar no puede ser negativa'})
        if quantity_to_purchase > requested:
            return jsonify({'success': False, 'message': 'Cantidad a comprar no puede exceder lo solicitado'})

        # Fecha límite de entrega del material comprado. Si no la mandan, se
        # hereda la de adquisición de la requisición.
        deadline_str = (request.form.get('purchase_deadline') or '').strip()
        deadline = None
        if deadline_str:
            try:
                deadline = datetime.strptime(deadline_str, '%Y-%m-%d').date()
            except ValueError:
                return jsonify({'success': False, 'message': 'Fecha límite de compra inválida'})

        old_status = item.item_status
        old_qty_purchase = item_pending_purchase(item)
        old_qty_supplied = item.quantity_supplied

        # La cantidad a comprar ahora vive en purchase_request, no en el renglón.
        sync_item_purchase(item, quantity_to_purchase, deadline=deadline, user=current_user)
        item.quantity_supplied = supplied

        # Determinar estado
        if quantity_to_purchase > 0:
            item.item_status = 'pendiente_compra'
        else:
            item.item_status = 'abastecido'
            # === ALERTA: Material abastecido (para el autor de la requisición) ===
            mat_name = item.material.name if item.material else item.new_material_name or 'Desconocido'
            create_system_alert(
                alert_type='material_abastecido',
                message=f'Material {mat_name}, de RQ{item.request.request_number} ha sido completamente abastecido',
                severity='success',
                target_user_id=item.request.user_id,
                request_id=item.request_id
            )

        # Recalcular estado de requisición
        recalculate_request_status(item.request)

        # === AUDIT LOG ===
        req_num = item.request.request_number if item.request else ''
        log_change('request_item', item.id, 'UPDATE', {
            'item_status':         (old_status, item.item_status),
            'cantidad_a_comprar':  (old_qty_purchase, quantity_to_purchase),
            'quantity_supplied':   (old_qty_supplied, item.quantity_supplied),
        }, notes=f'Análisis VS Stock — RQ{req_num}')

        db.session.commit()
        return jsonify({
            'success': True,
            'message': f'Análisis completado: {supplied} a abastecer, {quantity_to_purchase} a comprar',
            'new_status': item.item_status
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/request-item/<int:id>/cancel', methods=['POST'])
@login_required
def api_cancel_item(id):
    """Cancelar un material de la requisición (según request_permissions)."""
    try:
        item = RequestItem.query.get_or_404(id)
        denegado = deny_unless(item.request, 'cancel_item')
        if denegado:
            return denegado
        bloqueo = item_lock_reason(item)
        if bloqueo:
            return jsonify({'success': False, 'message': bloqueo}), 400

        estado_anterior = item.item_status
        item.item_status = 'cancelado'
        item.quantity_supplied = 0
        # Si se había pedido compra y compras aún no la cierra, ya no hace falta.
        sync_item_purchase(item, 0, user=current_user)
        retire_pending_change_requests(item, 'Sin efecto: el material se canceló.')
        recalculate_request_status(item.request)
        nombre = item.material.name if item.material else (item.new_material_name or 'material')
        log_change('request_item', item.id, 'UPDATE', {'item_status': (estado_anterior, 'cancelado')},
                   notes=f'RQ{item.request.request_number}: {nombre} cancelado')
        db.session.commit()
        return jsonify({'success': True, 'message': 'Material cancelado'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/request-item/<int:id>/mark-supplied', methods=['POST'])
@login_required
def api_mark_item_supplied(id):
    """Marcar item como abastecido (después de que llegue la compra)"""
    try:
        item = RequestItem.query.get_or_404(id)

        denegado = deny_unless(item.request, 'supply')
        if denegado:
            return denegado

        if item.item_status != 'pendiente_compra':
            return jsonify({'success': False, 'message': 'Esta acción solo aplica a items pendientes de compra'})

        old_status = item.item_status
        item.item_status = 'abastecido'
        item.quantity_supplied = item.quantity_requested

        # === ALERTA: Material abastecido (para el autor de la requisición) ===
        mat_name = item.material.name if item.material else item.new_material_name or 'Desconocido'
        req_num  = item.request.request_number if item.request else ''
        create_system_alert(
            alert_type='material_abastecido',
            message=f'Material {mat_name}, de RQ{req_num} ha sido completamente abastecido',
            severity='success',
            target_user_id=item.request.user_id,
            request_id=item.request_id
        )
        # Notificar también a líderes del departamento de la requisición
        notify_leaders(
            department=item.request.department if item.request else None,
            alert_type='material_abastecido',
            message=f'Material {mat_name} de RQ{req_num} ha sido abastecido',
            severity='success',
            request_id=item.request_id
        )

        recalculate_request_status(item.request)

        # === AUDIT LOG ===
        req_num = item.request.request_number if item.request else ''
        log_change('request_item', item.id, 'UPDATE', {
            'item_status': (old_status, 'abastecido'),
        }, notes=f'Marcar abastecido tras compra — RQ{req_num}')

        db.session.commit()
        return jsonify({'success': True, 'message': 'Material marcado como abastecido'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/request-item/<int:id>/partial-supply', methods=['POST'])
@login_required
def api_partial_supply_item(id):
    """Registrar entrega parcial de material de compras.
    Acepta JSON: { quantity_received: float }
    Acumula en quantity_supplied. Marca 'abastecido' solo cuando llega al total solicitado.
    """
    try:
        item = RequestItem.query.get_or_404(id)
        denegado = deny_unless(item.request, 'supply')
        if denegado:
            return denegado
        if item.item_status not in ['pendiente_compra', 'abastecido']:
            return jsonify({'success': False, 'message': 'Solo aplica a items en pendiente_compra o parcialmente abastecidos'})

        data = request.get_json(force=True) or {}
        qty_received = float(data.get('quantity_received', 0))
        if qty_received <= 0:
            return jsonify({'success': False, 'message': 'La cantidad recibida debe ser mayor a 0'})

        old_supplied = item.quantity_supplied or 0
        old_status   = item.item_status
        new_supplied = min(old_supplied + qty_received, item.quantity_requested)
        item.quantity_supplied = new_supplied

        # Lo recibido deja de estar pendiente de comprar.
        sync_item_purchase(item, max(0, item.quantity_requested - new_supplied), user=current_user)

        if new_supplied >= item.quantity_requested - 0.001:
            item.item_status = 'abastecido'
            status_msg = 'completamente abastecido'
        else:
            item.item_status = 'pendiente_compra'
            status_msg = f'parcialmente abastecido ({new_supplied:.2f}/{item.quantity_requested:.2f})'

        mat_name = item.material.name if item.material else item.new_material_name or 'Desconocido'
        req_num  = item.request.request_number if item.request else ''

        if item.item_status == 'abastecido' and old_status != 'abastecido':
            create_system_alert(
                alert_type='material_abastecido',
                message=f'Material {mat_name} de RQ{req_num} ha sido completamente abastecido',
                severity='success',
                target_user_id=item.request.user_id,
                request_id=item.request_id
            )
            notify_leaders(
                department=item.request.department if item.request else None,
                alert_type='material_abastecido',
                message=f'Material {mat_name} de RQ{req_num} completamente abastecido',
                severity='success',
                request_id=item.request_id
            )

        recalculate_request_status(item.request)
        log_change('request_item', item.id, 'UPDATE', {
            'quantity_supplied': (old_supplied, new_supplied),
            'item_status': (old_status, item.item_status),
        }, notes=f'Entrega parcial compra — RQ{req_num} — recibido: {qty_received}')

        db.session.commit()
        return jsonify({
            'success': True,
            'message': f'Material {status_msg}',
            'quantity_supplied': new_supplied,
            'item_status': item.item_status
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/api/request-item/<int:id>/details')
@login_required
def api_get_item_details(id):
    """Obtener detalles de un item para modales"""
    try:
        item = RequestItem.query.get_or_404(id)
        material = item.material

        return jsonify({
            'success': True,
            'item': {
                'id': item.id,
                'quantity_requested': item.quantity_requested,
                'quantity_supplied': item.quantity_supplied or 0,
                'quantity_to_purchase': item_pending_purchase(item),
                'item_status': item.item_status or 'pendiente',
                'item_notes': item.item_notes or '',
                'material_name': material.name if material else item.new_material_name,
                'material_code': material.code if material else item.new_material_code,
                'current_stock': material.current_stock if material else 0,
                'unit': material.unit if material else item.new_material_unit
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)})

@app.route('/api/project/<fp_code>')
@login_required
def get_project_info(fp_code):
    project = Project.query.filter_by(fp_code=fp_code).first()
    if project:
        return jsonify({
            'found': True,
            'name': project.name,
            'delivery_date': project.delivery_date.isoformat(),
            'production_start': project.production_start.isoformat(),
            'assembly_date': project.assembly_date.isoformat()
        })
    return jsonify({'found': False})

@app.route('/fabric-rolls')
@login_required
def fabric_rolls():
    search = request.args.get('search', '', type=str)
    location_filter = request.args.get('location', '', type=str)
    # Mostrar también los rollos terminados (agotados) para consultar su historial
    include_finished = request.args.get('include_finished', '', type=str)

    query = FabricRoll.query.join(Material)
    if not include_finished:
        query = query.filter(FabricRoll.remaining_length > 0)

    if search:
        query = query.filter(
            db.or_(
                FabricRoll.roll_number.contains(search),
                Material.name.contains(search),
                Material.code.contains(search)
            )
        )

    if location_filter:
        query = query.filter(FabricRoll.location == location_filter)

    # Rollos con longitud disponible primero, luego los terminados
    rolls = query.order_by(FabricRoll.remaining_length <= 0, FabricRoll.id.desc()).all()
    # Obtener solo materiales cuya categoría sea 'Telas'
    materials = Material.query.filter(Material.category.ilike('%tela%')).all()
    return render_template('fabric_rolls.html', rolls=rolls, materials=materials,
                           free_exit_enabled=get_free_exit_enabled(),
                           include_finished=include_finished)

@app.route('/stock-movements')
@login_required
def stock_movements():
    page = request.args.get('page', 1, type=int)

    # Filtros básicos
    movement_type  = request.args.get('type', '', type=str)
    material_filter = request.args.get('material', '', type=str)
    area_filter    = request.args.get('area', '', type=str)
    date_from      = request.args.get('date_from', '', type=str)
    date_to        = request.args.get('date_to', '', type=str)
    # Filtros de proyecto
    fp_filter      = request.args.get('fp', '', type=str).strip()
    proyecto_filter = request.args.get('proyecto', '', type=str).strip()
    cliente_filter = request.args.get('cliente', '', type=str).strip()
    # Filtro por rollo de tela de origen
    roll_filter    = request.args.get('roll', '', type=str).strip()

    query = StockMovement.query.join(Material)

    # El Jefe de Área solo ve salidas y retornos de su área.
    area_propia = area_scope()
    if area_propia:
        query = query.filter(
            func.lower(func.trim(StockMovement.area)) == area_propia.strip().lower(),
            StockMovement.movement_type.in_(('salida', 'retorno')),
        )

    # Filtro por rollo de tela: por número de rollo (busca en los rollos vinculados)
    if roll_filter:
        matched_roll_ids = [
            r.id for r in FabricRoll.query.filter(FabricRoll.roll_number.contains(roll_filter)).all()
        ]
        if matched_roll_ids:
            query = query.filter(StockMovement.fabric_roll_id.in_(matched_roll_ids))
        else:
            query = query.filter(StockMovement.fabric_roll_id == -1)  # sin resultados

    # Filtros de movimiento
    if movement_type:
        query = query.filter(StockMovement.movement_type == movement_type)

    if material_filter:
        query = query.filter(
            (Material.name.contains(material_filter)) |
            (Material.code.contains(material_filter))
        )

    if area_filter:
        query = query.filter(StockMovement.area.contains(area_filter))

    if date_from:
        try:
            query = query.filter(StockMovement.fecha >= datetime.strptime(date_from, '%Y-%m-%d').date())
        except ValueError:
            pass

    if date_to:
        try:
            query = query.filter(StockMovement.fecha <= datetime.strptime(date_to, '%Y-%m-%d').date())
        except ValueError:
            pass

    # Filtros de proyecto: trabajar con los fp_codes que coinciden
    if fp_filter or proyecto_filter or cliente_filter:
        proj_query = Project.query
        if fp_filter:
            proj_query = proj_query.filter(Project.fp_code.contains(fp_filter))
        if proyecto_filter:
            proj_query = proj_query.filter(Project.name.contains(proyecto_filter))
        if cliente_filter:
            proj_query = proj_query.filter(Project.client.contains(cliente_filter))
        matched_fps = [p.fp_code for p in proj_query.all()]
        if matched_fps:
            query = query.filter(StockMovement.fp_code.in_(matched_fps))
        else:
            # Sin resultados: forzar empty
            query = query.filter(StockMovement.fp_code == '__NO_MATCH__')

    movements = query.order_by(StockMovement.created_at.desc()).paginate(
        page=page, per_page=30, error_out=False)

    # Datos de proyecto para tooltip hover en columna FP
    fp_codes = {m.fp_code for m in movements.items if m.fp_code}
    projects_dict = {}   # fp_code -> dict con datos del proyecto
    if fp_codes:
        projs = Project.query.filter(Project.fp_code.in_(fp_codes)).all()
        for p in projs:
            projects_dict[p.fp_code] = {
                'nombre':  p.name or '',
                'cliente': p.client or '',
            }

    return render_template('stock_movements.html',
                           movements=movements,
                           projects_dict=projects_dict,
                           fp_filter=fp_filter,
                           proyecto_filter=proyecto_filter,
                           cliente_filter=cliente_filter,
                           roll_filter=roll_filter)



@app.route('/api/requests/approval', methods=['POST'])
@login_required
def approve_reject_request():
    """Aprobar o rechazar una requisición"""
    try:
        # Verificar permisos
        if not (current_user.role == 'admin' or current_user.is_leader):
            return jsonify({'success': False, 'message': 'Sin permisos para aprobar/rechazar requisiciones'})

        request_id = request.form.get('request_id')
        action = request.form.get('action')  # 'approve' o 'reject'
        reason = request.form.get('reason', '')
        comments = request.form.get('comments', '')

        req = Request.query.get_or_404(request_id)

        if req.status != 'pendiente':
            return jsonify({'success': False, 'message': 'Esta requisición ya fue procesada'})

        if action == 'approve':
            req.status = 'aprobada'
            req.approved_at = now_mx()
            req.approved_by = current_user.id

            # Si es requisición por incidencia, marcar como prioritaria
            if req.is_incident:
                req.status = 'en_proceso'  # Pasar directamente a proceso por ser incidencia

            message = 'Requisición aprobada exitosamente'

        elif action == 'reject':
            if not reason:
                return jsonify({'success': False, 'message': 'El motivo del rechazo es requerido'})

            req.status = 'cancelada'
            req.notes = f"{req.notes}\n\nRECHAZADA: {reason}" if req.notes else f"RECHAZADA: {reason}"

            message = 'Requisición rechazada'

        else:
            return jsonify({'success': False, 'message': 'Acción no válida'})

        # Agregar comentarios si existen
        if comments:
            req.notes = f"{req.notes}\n\nComentarios del aprobador: {comments}" if req.notes else f"Comentarios del aprobador: {comments}"

        db.session.commit()

        return jsonify({'success': True, 'message': message})

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al procesar solicitud: {str(e)}'})



# ===== AUDIT LOG — SOLO ADMIN =====
@app.route('/audit-log')
@login_required
def audit_log_view():
    if current_user.role != 'admin':
        flash('Acceso restringido a administradores.', 'danger')
        return redirect(url_for('dashboard'))

    page       = request.args.get('page', 1, type=int)
    table_f    = request.args.get('table', '')
    user_f     = request.args.get('user', type=int)
    action_f   = request.args.get('action', '')
    date_from  = request.args.get('date_from', '')
    date_to    = request.args.get('date_to', '')
    record_f   = request.args.get('record_id', type=int)

    q = AuditLog.query

    if table_f:
        q = q.filter(AuditLog.table_name == table_f)
    if user_f:
        q = q.filter(AuditLog.changed_by == user_f)
    if action_f:
        q = q.filter(AuditLog.action == action_f)
    if date_from:
        try:
            q = q.filter(AuditLog.changed_at >= datetime.strptime(date_from, '%Y-%m-%d'))
        except ValueError:
            pass
    if date_to:
        try:
            from datetime import timedelta
            q = q.filter(AuditLog.changed_at < datetime.strptime(date_to, '%Y-%m-%d') + timedelta(days=1))
        except ValueError:
            pass
    if record_f:
        q = q.filter(AuditLog.record_id == record_f)

    logs = q.order_by(AuditLog.changed_at.desc()).paginate(page=page, per_page=50, error_out=False)
    users = User.query.order_by(User.username).all()

    TABLE_LABELS = {
        'request':      'Requisición',
        'request_item': 'Item de Requisición',
        'material':     'Material',
        'fabric_roll':  'Rollo de Tela',
        'project':      'Proyecto',
    }

    return render_template('audit_log.html',
                           logs=logs,
                           users=users,
                           table_labels=TABLE_LABELS,
                           filter_table=table_f,
                           filter_user=user_f,
                           filter_action=action_f,
                           filter_date_from=date_from,
                           filter_date_to=date_to,
                           filter_record=record_f)


@app.route('/reports')
@login_required
def reports():
    # Líderes y almacenistas también pueden ver reportes; solo requisitadores sin is_leader quedan fuera
    if current_user.role == 'requisitador' and not current_user.is_leader:
        flash('Sección no disponible para requisitadores.', 'warning')
        return redirect(url_for('dashboard'))

    # Materiales con stock bajo (excluyendo min_stock = 0)
    low_stock = Material.query.filter(
        Material.min_stock > 0,
        Material.current_stock <= Material.min_stock
    ).order_by(Material.last_movement.desc()).all()

    # Materiales sin movimiento en 6 meses
    six_months_ago = now_mx() - timedelta(days=180)
    no_movement = Material.query.filter(
        (Material.last_movement < six_months_ago) | (Material.last_movement.is_(None))
    ).order_by(Material.last_movement.desc()).all()
    
    # Pendientes de compra: la fuente de verdad es purchase_request, no el
    # número suelto que antes vivía en request_item.quantity_to_purchase.
    estados = (PurchaseStatus.query.filter_by(is_active=True)
               .order_by(PurchaseStatus.sort_order.asc(), PurchaseStatus.id.asc()).all())
    # La plantilla los serializa a JSON, así que se mandan como diccionarios.
    purchase_statuses = [{'id': e.id, 'name': e.name, 'color': e.color,
                          'is_final': bool(e.is_final)} for e in estados]
    cerrados = {e.id for e in PurchaseStatus.query.filter_by(is_final=True).all()}

    compras = (PurchaseRequest.query
               .options(joinedload(PurchaseRequest.material),
                        joinedload(PurchaseRequest.status_ref),
                        joinedload(PurchaseRequest.item),
                        joinedload(PurchaseRequest.request).joinedload(Request.project))
               .order_by(PurchaseRequest.created_at.asc())
               .all())
    # MySQL no soporta NULLS LAST: las compras sin fecha límite se mandan al final
    # ordenando en Python.
    compras.sort(key=lambda c: (c.deadline is None, c.deadline or date.max,
                                c.created_at or datetime.min))

    pending_purchases_data = []
    for compra in compras:
        if compra.status_id in cerrados or (compra.status_id is None and compra.is_closed):
            continue
        if (compra.quantity or 0) <= 0:
            continue

        item = compra.item
        req  = compra.request or (item.request if item else None)
        proyecto = req.project if req else None
        material = compra.material

        pending_purchases_data.append({
            'id': compra.id,
            'item_id': item.id if item else None,
            'request_number': req.request_number if req else '',
            'purchase_number': compra.request_number,
            'material_id': compra.material_id or 0,
            'material_code': (material.code if material else
                              (item.new_material_code if item else '')) or '',
            'material_name': (material.name if material else
                              (item.new_material_name if item else '')) or '',
            'material_unit': (material.unit if material else
                              (item.new_material_unit if item else '')) or '',
            'project_name': proyecto.name if proyecto else 'N/A',
            'project_fp': proyecto.fp_code if proyecto else 'N/A',
            'client': (proyecto.client if proyecto else None) or 'N/A',
            'quantity': round(compra.quantity or 0, 2),
            'acquisition_deadline': (compra.deadline.strftime('%Y-%m-%d') if compra.deadline
                                     else (req.acquisition_deadline.strftime('%Y-%m-%d')
                                           if req and req.acquisition_deadline else '9999-12-31')),
            'created_at': compra.created_at.strftime('%Y-%m-%d') if compra.created_at else '1970-01-01',
            'status_id': compra.status_id,
            'status_label': compra.status_label,
            'status_color': compra.status_color,
            'supplier': compra.supplier or '',
        })

    # Estadísticas de devoluciones
    returns_stats = db.session.query(
        StockMovement.condition_on_return,
        db.func.count(StockMovement.id)
    ).filter(
        StockMovement.movement_type == 'retorno'
    ).group_by(StockMovement.condition_on_return).all()

    return render_template('reports.html',
                         low_stock=low_stock,
                         no_movement=no_movement,
                         returns_stats=returns_stats,
                         purchase_statuses=purchase_statuses,
                         pending_purchases_data=pending_purchases_data)
# ======== API: CAMBIOS A UNA REQUISICIÓN YA CERRADA A EDICIÓN ========

@app.route('/api/request-item/<int:item_id>/change-request', methods=['POST'])
@login_required
def api_create_item_change_request(item_id):
    """Almacén/admin sugiere intercambiar un material de una requisición creada por
    un requisitador. No surte efecto hasta que el autor la autoriza.
    """
    item = RequestItem.query.get_or_404(item_id)
    req  = item.request

    denegado = deny_unless(req, 'suggest_swap')
    if denegado:
        return denegado
    bloqueo = item_lock_reason(item)
    if bloqueo:
        return jsonify({'success': False, 'message': bloqueo}), 400

    # Almacén solo sugiere intercambios; cancelar un material es decisión del autor.
    change_type = (request.form.get('change_type') or 'intercambio').strip()
    if change_type != 'intercambio':
        return jsonify({'success': False, 'message': 'Almacén solo puede sugerir el intercambio de un material'}), 400

    if ItemChangeRequest.query.filter_by(request_item_id=item.id, status='pendiente').first():
        return jsonify({'success': False, 'message': 'Ese material ya tiene una solicitud de cambio esperando respuesta'}), 400

    nuevo_material = None
    nueva_cantidad = None
    if change_type == 'intercambio':
        nuevo_material_id = request.form.get('new_material_id', type=int)
        nuevo_material = Material.query.get(nuevo_material_id) if nuevo_material_id else None
        if not nuevo_material:
            return jsonify({'success': False, 'message': 'Debe elegir el material de reemplazo'}), 400
        if nuevo_material.id == item.material_id:
            return jsonify({'success': False, 'message': 'El material de reemplazo es el mismo que el actual'}), 400
        nueva_cantidad = request.form.get('new_quantity', type=float) or item.quantity_requested
        if nueva_cantidad <= 0:
            return jsonify({'success': False, 'message': 'La cantidad de reemplazo debe ser mayor a 0'}), 400

    cambio = ItemChangeRequest(
        request_item_id=item.id,
        request_id=req.id,
        change_type=change_type,
        new_material_id=nuevo_material.id if nuevo_material else None,
        new_quantity=nueva_cantidad,
        reason=(request.form.get('reason') or '').strip() or None,
        requested_by=current_user.id,
    )
    db.session.add(cambio)

    actual = item.material.name if item.material else (item.new_material_name or 'material')
    if change_type == 'intercambio':
        detalle = f'cambiar {actual} por {nuevo_material.name} ({nueva_cantidad:g} {nuevo_material.unit})'
    else:
        detalle = f'cancelar {actual}'

    create_system_alert(
        alert_type='cambio_requisicion',
        message=f'{current_user.username} solicita {detalle} en RQ{req.request_number}. Requiere tu autorización.',
        severity='warning',
        target_user_id=req.user_id,
        request_id=req.id,
    )

    db.session.flush()
    log_change('item_change_request', cambio.id, 'CREATE', {},
               notes=f'RQ{req.request_number}: sugerencia de {cambio.change_label} — {detalle}')
    db.session.commit()
    return jsonify({'success': True, 'message': 'Sugerencia enviada al autor de la requisición',
                    'change_id': cambio.id})


@app.route('/api/change-requests/<int:change_id>/resolve', methods=['POST'])
@login_required
def api_resolve_item_change_request(change_id):
    """El autor de la requisición acepta o rechaza el cambio propuesto."""
    cambio = ItemChangeRequest.query.get_or_404(change_id)
    req = cambio.request

    # Solo el autor (requisitador) autoriza o rechaza lo que sugiere almacén.
    denegado = deny_unless(req, 'accept_swap')
    if denegado:
        return denegado
    if cambio.status != 'pendiente':
        return jsonify({'success': False, 'message': f'Esa solicitud ya fue {cambio.status}'}), 400

    decision = (request.form.get('decision') or '').strip()
    if decision not in ('aceptar', 'rechazar'):
        return jsonify({'success': False, 'message': 'Decisión inválida'}), 400

    item = cambio.item
    cambio.resolved_by = current_user.id
    cambio.resolved_at = now_mx()
    cambio.response_notes = (request.form.get('notes') or '').strip() or None

    if decision == 'rechazar':
        cambio.status = 'rechazado'
        create_system_alert(
            alert_type='cambio_requisicion',
            message=f'{current_user.username} rechazó la solicitud de {cambio.change_label.lower()} en RQ{req.request_number}',
            severity='info',
            target_user_id=cambio.requested_by,
            request_id=req.id,
        )
        log_change('item_change_request', cambio.id, 'UPDATE', {'status': ('pendiente', 'rechazado')},
                   notes=f'RQ{req.request_number}: cambio rechazado')
        db.session.commit()
        return jsonify({'success': True, 'message': 'Solicitud rechazada'})

    # Aceptada: aplicar el cambio
    bloqueo = item_lock_reason(item)
    if bloqueo:
        return jsonify({'success': False, 'message': bloqueo}), 400
    cambio.status = 'aceptado'
    anterior = item.material.name if item.material else (item.new_material_name or 'material')

    if cambio.change_type == 'cancelacion':
        # Sugerencias de cancelación creadas antes de las reglas actuales.
        item.item_status = 'cancelado'
        item.quantity_supplied = 0
        sync_item_purchase(item, 0, user=current_user)
        retire_pending_change_requests(item, 'Sin efecto: el material se canceló.', excepto_id=cambio.id)
        recalculate_request_status(req)
        detalle = f'{anterior} cancelado'
    else:
        # Mismo intercambio que el directo: conserva el renglón, lo regresa a
        # pendiente y borra la compra solicitada.
        resumen = apply_item_swap(item, cambio.new_material, cambio.new_quantity,
                                  user=current_user, excepto_cambio_id=cambio.id)
        log_item_swap(item, resumen, f'intercambio sugerido por almacén y autorizado por {current_user.username}')
        detalle = f'{anterior} → {cambio.new_material.name}'
        if resumen['compras_borradas']:
            detalle += ' (se borró la compra solicitada)'

    create_system_alert(
        alert_type='cambio_requisicion',
        message=f'{current_user.username} autorizó {cambio.change_label.lower()} en RQ{req.request_number}: {detalle}',
        severity='success',
        target_user_id=cambio.requested_by,
        request_id=req.id,
    )
    log_change('item_change_request', cambio.id, 'UPDATE', {'status': ('pendiente', 'aceptado')},
               notes=f'RQ{req.request_number}: {cambio.change_label} aplicada — {detalle}')
    db.session.commit()
    return jsonify({'success': True, 'message': f'Cambio aplicado: {detalle}'})


@app.route('/api/change-requests/pending')
@login_required
def api_pending_change_requests():
    """Solicitudes de cambio esperando respuesta del usuario actual."""
    consulta = (ItemChangeRequest.query
                .options(joinedload(ItemChangeRequest.item).joinedload(RequestItem.material),
                         joinedload(ItemChangeRequest.request),
                         joinedload(ItemChangeRequest.new_material),
                         joinedload(ItemChangeRequest.requester))
                .filter(ItemChangeRequest.status == 'pendiente'))

    req_id = request.args.get('request_id', type=int)
    if req_id:
        consulta = consulta.filter(ItemChangeRequest.request_id == req_id)
    elif current_user.role != 'admin':
        consulta = consulta.join(Request, ItemChangeRequest.request_id == Request.id)\
                           .filter(Request.user_id == current_user.id)

    cambios = consulta.order_by(ItemChangeRequest.requested_at.desc()).all()
    return jsonify({'success': True, 'changes': [{
        'id': c.id,
        'request_id': c.request_id,
        'request_number': c.request.request_number if c.request else '',
        'change_type': c.change_type,
        'change_label': c.change_label,
        'current_material': (c.item.material.name if c.item and c.item.material
                             else (c.item.new_material_name if c.item else '')) or '',
        'current_quantity': c.item.quantity_requested if c.item else 0,
        'new_material': c.new_material.name if c.new_material else '',
        'new_quantity': c.new_quantity,
        'reason': c.reason or '',
        'requested_by': c.requester.username if c.requester else '',
        'requested_at': c.requested_at.strftime('%d/%m/%Y %H:%M') if c.requested_at else '',
        'is_mine': c.request.user_id == current_user.id if c.request else False,
    } for c in cambios]})


# ======== API: CATÁLOGO DE ESTADOS DE COMPRA ========

@app.route('/api/purchase-statuses', methods=['GET'])
@login_required
def api_purchase_statuses():
    """Estados disponibles para el seguimiento de una compra."""
    estados = (PurchaseStatus.query.filter_by(is_active=True)
               .order_by(PurchaseStatus.sort_order.asc(), PurchaseStatus.id.asc()).all())
    return jsonify({'success': True, 'statuses': [{
        'id': e.id, 'name': e.name, 'color': e.color,
        'sort_order': e.sort_order, 'is_final': bool(e.is_final),
    } for e in estados]})


@app.route('/api/purchase-statuses', methods=['POST'])
@login_required
def api_create_purchase_status():
    """Alta de un estado del catálogo. Lo define el encargado de compras."""
    if current_user.role not in ('admin', 'almacenista'):
        return jsonify({'success': False, 'message': 'Sin permisos para editar el catálogo de estados'}), 403

    nombre = (request.form.get('name') or '').strip()
    if not nombre:
        return jsonify({'success': False, 'message': 'El nombre del estado es obligatorio'}), 400
    if PurchaseStatus.query.filter(func.lower(PurchaseStatus.name) == nombre.lower()).first():
        return jsonify({'success': False, 'message': f'Ya existe un estado llamado "{nombre}"'}), 400

    ultimo = PurchaseStatus.query.order_by(PurchaseStatus.sort_order.desc()).first()
    estado = PurchaseStatus(
        name=nombre,
        color=(request.form.get('color') or 'secondary').strip(),
        sort_order=(ultimo.sort_order + 10) if ultimo else 10,
        is_final=request.form.get('is_final') in ('1', 'true', 'on'),
    )
    db.session.add(estado)
    db.session.commit()
    log_change('purchase_status', estado.id, 'CREATE', {}, notes=f'Estado de compra "{nombre}" creado')
    return jsonify({'success': True, 'message': f'Estado "{nombre}" creado',
                    'status': {'id': estado.id, 'name': estado.name, 'color': estado.color,
                               'is_final': bool(estado.is_final)}})


@app.route('/api/purchase-statuses/<int:status_id>', methods=['PUT', 'DELETE'])
@login_required
def api_update_purchase_status(status_id):
    if current_user.role not in ('admin', 'almacenista'):
        return jsonify({'success': False, 'message': 'Sin permisos para editar el catálogo de estados'}), 403

    estado = PurchaseStatus.query.get_or_404(status_id)

    if request.method == 'DELETE':
        # Baja lógica: las compras que ya lo usan conservan su historial.
        estado.is_active = False
        db.session.commit()
        log_change('purchase_status', estado.id, 'UPDATE', {'is_active': (True, False)},
                   notes=f'Estado de compra "{estado.name}" desactivado')
        return jsonify({'success': True, 'message': f'Estado "{estado.name}" desactivado'})

    anterior = (estado.name, estado.color, estado.is_final)
    if request.form.get('name'):
        estado.name = request.form['name'].strip()
    if request.form.get('color'):
        estado.color = request.form['color'].strip()
    if request.form.get('sort_order'):
        estado.sort_order = int(request.form['sort_order'])
    if 'is_final' in request.form:
        estado.is_final = request.form.get('is_final') in ('1', 'true', 'on')
    db.session.commit()
    log_change('purchase_status', estado.id, 'UPDATE', {
        'name':     (anterior[0], estado.name),
        'color':    (anterior[1], estado.color),
        'is_final': (anterior[2], estado.is_final),
    }, notes='Estado de compra actualizado')
    return jsonify({'success': True, 'message': 'Estado actualizado'})


@app.route('/api/purchases/<int:purchase_id>/status', methods=['POST'])
@login_required
def api_set_purchase_status(purchase_id):
    """Cambia el estado de una compra desde el reporte de compras pendientes."""
    if current_user.role not in ('admin', 'almacenista'):
        return jsonify({'success': False, 'message': 'Sin permisos para mover compras'}), 403

    compra = PurchaseRequest.query.get_or_404(purchase_id)
    status_id = request.form.get('status_id', type=int)
    estado = PurchaseStatus.query.get(status_id) if status_id else None
    if not estado:
        return jsonify({'success': False, 'message': 'Estado no encontrado'}), 400

    anterior = compra.status_label
    compra.status_id = estado.id
    compra.status = estado.name.lower().replace(' ', '_')
    if request.form.get('supplier') is not None:
        compra.supplier = (request.form.get('supplier') or '').strip() or None
    if request.form.get('deadline'):
        try:
            compra.deadline = datetime.strptime(request.form['deadline'], '%Y-%m-%d').date()
        except ValueError:
            return jsonify({'success': False, 'message': 'Fecha límite inválida'}), 400

    # Al cerrar la compra, el espejo request_item.quantity_to_purchase deja de
    # reflejar lo pendiente. Se recalcula para que sp_resumen_fp —que lee esa
    # columna— no siga reportando una compra que ya se cerró.
    if estado.is_final and compra.item:
        db.session.flush()
        compra.item.quantity_to_purchase = item_pending_purchase(compra.item)

    # Si compras cierra la compra, el renglón deja de estar pendiente de compra.
    if estado.is_final and compra.item and compra.item.item_status == 'pendiente_compra':
        item = compra.item
        if estado.name.lower() != 'cancelada':
            item.quantity_supplied = item.quantity_requested
            item.item_status = 'abastecido'
            create_system_alert(
                alert_type='material_abastecido',
                message=f'La compra de {compra.material.name if compra.material else "material"} '
                        f'de RQ{item.request.request_number} fue marcada como {estado.name}',
                severity='success',
                target_user_id=item.request.user_id,
                request_id=item.request_id,
            )
        recalculate_request_status(item.request)

    db.session.commit()
    log_change('purchase_request', compra.id, 'UPDATE',
               {'status': (anterior, estado.name)},
               notes=f'Compra {compra.request_number}: {anterior} → {estado.name}')
    return jsonify({'success': True, 'message': f'Compra marcada como "{estado.name}"',
                    'status_label': estado.name, 'status_color': estado.color,
                    'is_final': bool(estado.is_final)})


@app.route('/leader-dashboard')
@login_required
def leader_dashboard():
    if not (current_user.is_leader or current_user.role == 'admin'):
        flash('Acceso denegado')
        return redirect(url_for('dashboard'))

    dept_param = (request.args.get('dept') or '').strip()
    if current_user.role == 'admin':
        scope_all = (dept_param.upper() == 'ALL' or dept_param == '')
        department = None if scope_all else dept_param
    else:
        department = current_user.department
        scope_all = False

    today = now_mx().date()
    start_month = today.replace(day=1)
    next_month = (start_month + timedelta(days=32)).replace(day=1)

    q = Request.query.filter(Request.created_at >= start_month,
                             Request.created_at < next_month)
    if not scope_all:
        q = q.filter(Request.department == department)

    total_requests_month   = q.count()
    pending_approval_count = q.filter(Request.status == 'pendiente').count()
    completed_count        = q.filter(Request.status == 'completada').count()
    efficiency = round((completed_count / total_requests_month) * 100, 1) if total_requests_month else 0.0

    dept_requests = q.order_by(Request.created_at.desc()).all()
    pending_requests = q.filter(Request.status == 'pendiente').order_by(Request.created_at.asc()).limit(50).all()

    if scope_all:
        team_members = User.query.count()
        active_members = db.session.query(User.id).join(Request, Request.user_id == User.id)\
            .filter(Request.created_at >= start_month, Request.created_at < next_month)\
            .distinct().count()
    else:
        team_members = User.query.filter(User.department == department).count()
        active_members = db.session.query(User.id).join(Request, Request.user_id == User.id)\
            .filter(User.department == department,
                    Request.created_at >= start_month,
                    Request.created_at < next_month)\
            .distinct().count()
    productivity = round((active_members / team_members) * 100) if team_members else 0

    top_users_q = db.session.query(
        User.username.label('username'),
        func.count(Request.id).label('req_count')
    ).join(Request, Request.user_id == User.id)\
     .filter(Request.created_at >= start_month, Request.created_at < next_month)
    if not scope_all:
        top_users_q = top_users_q.filter(Request.department == department)
    top_users = top_users_q.group_by(User.id).order_by(func.count(Request.id).desc()).limit(5).all()

    top_materials_q = db.session.query(
        Material.code.label('code'),
        Material.name.label('name'),
        func.count(RequestItem.id).label('reqs')
    ).join(RequestItem, RequestItem.material_id == Material.id)\
     .join(Request, Request.id == RequestItem.request_id)\
     .filter(Request.created_at >= start_month, Request.created_at < next_month)
    if not scope_all:
        top_materials_q = top_materials_q.filter(Request.department == department)
    top_materials = top_materials_q.group_by(Material.id).order_by(func.count(RequestItem.id).desc()).limit(5).all()

    projects_q = Project.query
    if not scope_all:
        projects_q = projects_q.join(Request, Request.project_id == Project.id)\
            .filter(Request.created_at >= start_month,
                    Request.created_at < next_month,
                    Request.department == department)
    projects_active = projects_q.filter(Project.status == 'activo').order_by(Project.delivery_date.asc()).limit(5).all()

    # --- progreso de proyecto para el template (evita min/max en Jinja) ---
    project_progress = {}
    for p in projects_active:
        if p.delivery_date:
            days_to_delivery = (p.delivery_date - today).days   # >0 si falta; <0 si ya pasó
            raw = ((-days_to_delivery) / 90.0) * 100.0          # misma fórmula de tu template
            pct = int(max(0, min(100, raw)))                    # clamp 0..100
        else:
            pct = 0
        project_progress[p.id] = pct

    # Actividad reciente (combinada, real)
    recent_requests_q = q.order_by(Request.created_at.desc()).limit(10).all()
    recent_moves_q = []
    if hasattr(StockMovement, 'created_at'):
        recent_moves_q = StockMovement.query.order_by(StockMovement.created_at.desc()).limit(10).all()

    def _req_entry(r):
        return {'type': 'request', 'title': f"Requisición {r.status.capitalize()}",
                'subtitle': f"{r.request_number} - {(r.user.username if r.user else 'N/A')}",
                'when': r.created_at}
    def _mv_entry(m):
        try:
            when = datetime.combine(m.fecha, m.hora) if (m.fecha and m.hora) else now_mx()
        except Exception:
            when = now_mx()
        return {'type': 'movement', 'title': f"Movimiento: {m.movement_type.capitalize()}",
                'subtitle': f"{m.idm} - {m.personal or 'N/A'}", 'when': when}

    activity_recent_raw = [_req_entry(r) for r in recent_requests_q] + [_mv_entry(m) for m in recent_moves_q]
    activity_recent = sorted(activity_recent_raw, key=lambda x: x['when'], reverse=True)[:10]

    # Aprobadas vs rechazadas por semana (portable, sin floor())
    days_in_month = (next_month - start_month).days
    weeks_count = (days_in_month + 6) // 7
    week_labels = [f"Semana {i}" for i in range(1, weeks_count + 1)]
    approved_per_week = [0] * weeks_count
    rejected_per_week = [0] * weeks_count
    for status, dt in q.with_entities(Request.status, Request.created_at).all():
        idx = (dt.day - 1) // 7
        if 0 <= idx < weeks_count:
            if status == 'completada':
                approved_per_week[idx] += 1
            elif status == 'rechazada':
                rejected_per_week[idx] += 1

    status_colors = {
        'pendiente':  'warning',
        'aprobada':   'primary',
        'en_proceso': 'info',
        'completada': 'success',
        'rechazada':  'danger',
        'cancelada':  'secondary'
    }

    period_label = start_month.strftime('%B %Y')
    now = now_mx()

    return render_template(
        'leader_dashboard.html',
        total_requests_month=total_requests_month,
        pending_approval_count=pending_approval_count,
        completed_count=completed_count,
        efficiency=efficiency,
        dept_requests=dept_requests,
        pending_requests=pending_requests,
        team_members=team_members,
        active_members=active_members,
        productivity=productivity,
        top_users=top_users,
        top_materials=top_materials,
        projects_active=projects_active,
        project_progress=project_progress,     # <--- NUEVO
        activity_recent=activity_recent,
        week_labels=week_labels,
        approved_per_week=approved_per_week,
        rejected_per_week=rejected_per_week,
        period_label=period_label,
        scope_all=scope_all,
        department=(department or 'TODOS'),
        now=now,
        status_colors=status_colors
    )
# ============= NUEVAS RUTAS API =============

# Ruta para obtener lista de materiales (API)
@app.route('/api/materials/list')
@login_required
def get_materials_list():
    # Obtener materiales activos que no sean rollos de tela y cuya categoría no incluya 'tela'
    materials = Material.query.filter(
        Material.is_active == True,
        Material.is_fabric_roll == False,
        ~Material.category.ilike('%tela%')
    ).all()

    materials_data = []

    for material in materials:
        materials_data.append({
            'id': material.id,
            'code': material.code,
            'name': material.name,
            'current_stock': material.current_stock,
            'unit': material.unit,
            'category': material.category
        })

    return jsonify({'materials': materials_data})


# Ruta para obtener TODOS los materiales activos (incluyendo telas) — para transferencia de stock
@app.route('/api/materials/list-all')
@login_required
def get_all_materials_list():
    """Devuelve todos los materiales activos ordenados por nombre.
    Se usa en el selector de destino al deshabilitar un material.
    """
    materials = Material.query.filter(
        Material.is_active == True
    ).order_by(Material.name).all()

    materials_data = [
        {
            'id': m.id,
            'code': m.code,
            'name': m.name,
            'current_stock': m.current_stock,
            'unit': m.unit,
            'category': m.category
        }
        for m in materials
    ]

    return jsonify({'materials': materials_data})

@app.route('/api/empleados/list')
@login_required
def get_empleados_activos_list():
    try:
        empleados = remote_db.get_empleados_activos()
        return jsonify({'success': True, 'empleados': empleados})
    except Exception as e:
        app.logger.error(f"Error al obtener empleados: {e}")
        return jsonify({'success': False, 'message': 'No se pudieron cargar los empleados'}), 500

# Ruta para obtener movimientos pendientes de retorno
@app.route('/api/stock/movements/pending-returns')
@login_required
def get_pending_returns():
    pending_movements = StockMovement.query.filter_by(
        movement_type='salida',
        returned=False
    ).join(Material).all()

    movements_data = []
    for movement in pending_movements:
        movements_data.append({
            'id': movement.id,
            'material_code': movement.material.code,
            'material_name': movement.material.name,
            'quantity': movement.quantity,
            'unit': movement.material.unit,
            'date': movement.created_at.strftime('%d/%m/%Y'),
            'user': movement.user.username,
            'area': movement.area or 'N/A'
        })

    return jsonify({'movements': movements_data})

# Ruta para importar movimientos desde Excel
@app.route('/api/stock/movements/import', methods=['POST'])
@login_required
def import_movements():
    if 'file' not in request.files:
        return jsonify({'success': False, 'message': 'No se seleccionó archivo'})

    file = request.files['file']
    if file.filename == '':
        return jsonify({'success': False, 'message': 'No se seleccionó archivo'})

    if not allowed_file(file.filename):
        return jsonify({'success': False, 'message': 'Tipo de archivo no permitido'})

    try:
        # Guardar archivo temporalmente
        filename = secure_filename(file.filename)
        timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
        filename = f"{timestamp}_{filename}"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)

        # Leer archivo Excel/CSV
        if filename.endswith('.csv'):
            df = pd.read_csv(filepath)
        else:
            df = pd.read_excel(filepath)

        # Validar columnas requeridas
        required_columns = ['IDM', 'Material', 'Movimiento', 'Cantidad', 'Rollos', 'FP', 'Fecha', 'Hora', 'Personal', 'Area']
        missing_columns = [col for col in required_columns if col not in df.columns]

        if missing_columns:
            os.remove(filepath)  # Limpiar archivo temporal
            return jsonify({
                'success': False,
                'message': f'Columnas faltantes: {", ".join(missing_columns)}'
            })

        # Procesar datos
        imported_count = 0
        errors = []

        for index, row in df.iterrows():
            try:
                # Validar fila
                row_errors = validate_excel_row(row, index + 2)
                if row_errors:
                    errors.extend([f"Fila {index + 2}: {error}" for error in row_errors])
                    continue

                # Buscar material por código
                material = Material.query.filter_by(code=str(row['Material']).strip()).first()
                if not material:
                    errors.append(f"Fila {index + 2}: Material '{row['Material']}' no encontrado")
                    continue

                # Validar tipo de movimiento
                movement_type = str(row['Movimiento']).lower().strip()

                # Procesar fecha y hora
                try:
                    if pd.isna(row['Fecha']):
                        fecha = now_mx().date()
                    else:
                        fecha = pd.to_datetime(row['Fecha']).date()

                    if pd.isna(row['Hora']):
                        hora = now_mx().time()
                    else:
                        if isinstance(row['Hora'], str):
                            hora = datetime.strptime(row['Hora'], '%H:%M').time()
                        else:
                            hora = row['Hora']
                except Exception as e:
                    fecha = now_mx().date()
                    hora = now_mx().time()
                    errors.append(f"Fila {index + 2}: Error en fecha/hora, usando valores actuales")

                # Crear movimiento
                movement = StockMovement(
                    idm=str(row['IDM']).strip() if not pd.isna(row['IDM']) else None,
                    material_id=material.id,
                    movement_type=movement_type,
                    quantity=float(row['Cantidad']),
                    rollos=int(row['Rollos']) if not pd.isna(row['Rollos']) else 0,
                    fp_code=str(row['FP']).strip() if not pd.isna(row['FP']) else None,
                    fecha=fecha,
                    hora=hora,
                    personal=str(row['Personal']).strip() if not pd.isna(row['Personal']) else None,
                    requester=(str(row['Solicitante']).strip()
                               if 'Solicitante' in row.index and not pd.isna(row['Solicitante']) else None),
                    area=str(row['Area']).strip() if not pd.isna(row['Area']) else None,
                    user_id=current_user.id,
                    notes=f"Importado desde Excel: {filename}"
                )

                db.session.add(movement)

                # Actualizar stock del material
                if movement_type == 'entrada':
                    material.current_stock += movement.quantity
                elif movement_type == 'salida':
                    material.current_stock -= movement.quantity
                # Para retorno, no se actualiza automáticamente el stock

                material.last_movement = now_mx()
                imported_count += 1

            except Exception as e:
                errors.append(f"Fila {index + 2}: Error al procesar - {str(e)}")
                continue

        # Guardar cambios
        db.session.commit()

        # Limpiar archivo temporal
        os.remove(filepath)

        return jsonify({
            'success': True,
            'message': f'Importación completada: {imported_count} movimientos procesados',
            'imported_count': imported_count,
            'errors': errors[:10]  # Limitar a 10 errores para no saturar la respuesta
        })

    except Exception as e:
        if 'filepath' in locals() and os.path.exists(filepath):
            os.remove(filepath)
        return jsonify({'success': False, 'message': f'Error al procesar archivo: {str(e)}'})

# Ruta para descargar plantilla de Excel
@app.route('/api/stock/movements/template')
@login_required
def download_movements_template():
    # Crear DataFrame con las columnas requeridas
    template_data = {
        'IDM': ['IDM001', 'IDM002'],
        'Material': ['MAT-001', 'MAT-002'],
        'Movimiento': ['entrada', 'salida'],
        'Cantidad': [100, 50],
        'Rollos': [1, 2],
        'FP': ['FP-2025-001', 'FP-2025-002'],
        'Fecha': ['2025-06-12', '2025-06-12'],
        'Hora': ['10:30', '14:15'],
        'Personal': ['Juan Pérez', 'María García'],
        'Solicitante': ['Luis Hernández', ''],
        'Area': ['Producción', 'Almacén']
    }

    df = pd.DataFrame(template_data)

    # Crear archivo temporal
    timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
    filename = f'plantilla_movimientos_{timestamp}.xlsx'
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

    # Guardar Excel con formato
    with pd.ExcelWriter(filepath, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Movimientos', index=False)

        # Obtener la hoja de trabajo
        worksheet = writer.sheets['Movimientos']

        # Ajustar ancho de columnas
        for column in worksheet.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = min(max_length + 2, 20)
            worksheet.column_dimensions[column_letter].width = adjusted_width

    return send_file(filepath, as_attachment=True, download_name=filename)


# Agregar estas rutas a tu app.py después de la ruta add_material

@app.route('/api/materials/<int:material_id>/disable', methods=['POST'])
@login_required
def disable_material(material_id):
    """
    Deshabilita (baja lógica) un material – solo admins.
    Si tiene stock: requiere transfer_to_id para mover el stock al material destino.
    Si stock=0: lo deshabilita directamente.
    """
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Solo los administradores pueden deshabilitar materiales.'}), 403

    material = Material.query.get_or_404(material_id)

    if not material.is_active:
        return jsonify({'success': False, 'message': 'El material ya está deshabilitado.'}), 400

    data = request.get_json() or {}
    transfer_to_id = data.get('transfer_to_id')

    try:
        if material.current_stock > 0:
            if not transfer_to_id:
                return jsonify({
                    'success': False,
                    'needs_transfer': True,
                    'stock': material.current_stock,
                    'unit': material.unit,
                    'message': f'El material tiene {material.current_stock} {material.unit} en stock. Seleccione un material destino.'
                }), 422

            dest = Material.query.get(int(transfer_to_id))
            if not dest or not dest.is_active:
                return jsonify({'success': False, 'message': 'Material destino no válido o inactivo.'}), 400
            if dest.id == material.id:
                return jsonify({'success': False, 'message': 'No puede transferir al mismo material.'}), 400

            qty_to_transfer = material.current_stock

            # Registrar ajuste negativo en el material origen (sale del inventario)
            mov_out = StockMovement(
                material_id=material.id,
                movement_type='ajuste',
                quantity=-qty_to_transfer,
                notes=f'Transferencia por deshabilitar material → {dest.name} ({dest.code})',
                user_id=current_user.id,
                fecha=now_mx().date(),
                hora=now_mx().time(),
            )
            db.session.add(mov_out)

            # Registrar entrada en el material destino
            mov_in = StockMovement(
                material_id=dest.id,
                movement_type='ajuste',
                quantity=qty_to_transfer,
                notes=f'Transferencia recibida de material deshabilitado: {material.name} ({material.code})',
                user_id=current_user.id,
                fecha=now_mx().date(),
                hora=now_mx().time(),
            )
            db.session.add(mov_in)

            # Actualizar stocks
            dest.current_stock += qty_to_transfer
            material.current_stock = 0

        # Deshabilitar material
        material.is_active = False
        material.disabled_at = now_mx()
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Material "{material.name}" deshabilitado correctamente.'
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'}), 500


@app.route('/materials/<int:material_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_material(material_id):
    if current_user.role == 'requisitador':
        flash('No tienes permisos para editar materiales.', 'danger')
        return redirect(url_for('materials'))

    """Editar un material existente"""
    material = Material.query.get_or_404(material_id)

    if request.method == 'POST':
        try:
            # Verificar si es una acción de eliminación
            if request.form.get('action') == 'delete':
                # Solo admins pueden eliminar
                if current_user.role != 'admin':
                    return jsonify({
                        'success': False,
                        'message': 'Solo los administradores pueden eliminar materiales'
                    })
                # Solo si stock es 0
                if material.current_stock > 0:
                    return jsonify({
                        'success': False,
                        'message': 'No se puede eliminar un material con stock. El stock actual debe ser 0.'
                    })
                return delete_material(material_id)

            # Validar stocks (solo si ambos son mayores que 0)
            min_stock = float(request.form.get('min_stock', 0) or 0)
            max_stock = float(request.form.get('max_stock', 0) or 0)
            if min_stock > 0 and max_stock > 0 and min_stock >= max_stock:
                return jsonify({
                    'success': False,
                    'message': 'El stock máximo debe ser mayor al stock mínimo'
                })

            # === CAPTURAR VALORES ACTUALES ANTES DE SOBRESCRIBIR ===
            old_name       = material.name
            old_unit       = material.unit
            old_category   = material.category
            old_min_stock  = material.min_stock
            old_max_stock  = material.max_stock
            old_unit_cost  = material.unit_cost
            old_can_recycle = material.can_recycle
            old_can_reuse  = material.can_reuse
            old_is_recycled = material.is_recycled
            old_is_consumible = material.is_consumible

            # Actualizar campos básicos
            material.name = request.form['name']
            material.description = request.form.get('description', '')

            # Manejar categoría
            category = request.form.get('category', '')
            material.category = category

            # Determinar si es tela basado en categoría
            is_fabric = category.lower() in ['tela', 'telas', 'fabric', 'fabrics'] if category else False
            material.is_fabric_roll = is_fabric

            # Manejar unidad
            unit = request.form.get('unit', '')

            # Protección: si el formulario envía un diccionario serializado como string
            if unit and unit.startswith('{'):
                try:
                    import ast
                    unit_dict = ast.literal_eval(unit)
                    unit = unit_dict.get('symbol') or unit_dict.get('singular') or unit_dict.get('name') or unit_dict.get('abbreviation') or str(unit_dict.get('id', ''))
                except (ValueError, SyntaxError):
                    pass

            # Truncar a 50 caracteres (tamaño de la columna en BD)
            if unit and len(unit) > 50:
                unit = unit[:50]

            material.unit = unit

            # Ancho de tela
            if is_fabric and request.form.get('fabric_width'):
                material.fabric_width = float(request.form.get('fabric_width') or 0)

            # Actualizar stocks y costos
            material.min_stock = min_stock
            material.max_stock = max_stock

            # Solo admins pueden cambiar costos
            if current_user.role == 'admin':
                material.unit_cost = float(request.form.get('unit_cost') or 0)

            # Actualizar opciones de reciclaje: puede ser reciclable y reutilizable a la vez
            material.can_recycle = bool(request.form.get('can_recycle'))
            material.can_reuse = bool(request.form.get('can_reuse'))
            material.is_recycled = bool(request.form.get('is_recycled'))

            # Material origen si es reciclado
            if material.is_recycled and request.form.get('recycled_from_id'):
                material.recycled_from_id = int(request.form.get('recycled_from_id'))
            else:
                material.recycled_from_id = None

            material.is_consumible = bool(request.form.get('is_consumible'))

            # Actualizar timestamp de modificación
            material.updated_at = now_mx()

            # === AUDIT LOG ===
            log_change('material', material.id, 'UPDATE', {
                'name':         (old_name, material.name),
                'unit':         (old_unit, material.unit),
                'category':     (old_category, material.category),
                'min_stock':    (old_min_stock, material.min_stock),
                'max_stock':    (old_max_stock, material.max_stock),
                'unit_cost':    (old_unit_cost, material.unit_cost),
                'can_recycle':  (old_can_recycle, material.can_recycle),
                'can_reuse':    (old_can_reuse, material.can_reuse),
                'is_recycled':  (old_is_recycled, material.is_recycled),
                'is_consumible':(old_is_consumible, material.is_consumible),
            }, notes=f'Edición de material — {material.code}')

            db.session.commit()

            return jsonify({
                'success': True,
                'message': 'Material actualizado exitosamente',
                'redirect_url': url_for('materials')
            })

        except ValueError as e:
            return jsonify({
                'success': False,
                'message': f'Error en los datos numéricos: {str(e)}'
            })
        except Exception as e:
            db.session.rollback()
            app.logger.error(f"Error actualizando material {material_id}: {e}")
            return jsonify({
                'success': False,
                'message': f'Error al actualizar material: {str(e)}'
            })

    # GET request - mostrar formulario de edición

    # Obtener categorías y unidades remotas
    raw_remote_categories = get_remote_categories_for_select()
    remote_categories = []
    for cat in raw_remote_categories or []:
        if isinstance(cat, dict):
            name = (cat.get('name') or cat.get('categoria') or cat.get('category') or '').strip()
            is_fabric = bool(cat.get('is_fabric'))
        else:
            name = str(cat).strip()
            is_fabric = False

        if name:
            remote_categories.append({
                'name': name,
                'is_fabric': is_fabric
            })

    # Si la categoría actual no viene del catálogo remoto, agregarla para que
    # el formulario no la pierda al guardar otros cambios.
    current_category = (material.category or '').strip()
    if current_category and not any(
        (cat['name'] or '').strip().casefold() == current_category.casefold()
        for cat in remote_categories
    ):
        remote_categories.append({
            'name': current_category,
            'is_fabric': bool(material.is_fabric_roll)
        })

    remote_units = get_remote_units_for_select()

    # Obtener categorías locales como fallback
    local_categories = db.session.query(Material.category).distinct().filter(
        Material.category.isnot(None)
    ).all()
    local_categories = [cat[0] for cat in local_categories]

    # Obtener materiales reciclables para dropdown "Es Reciclado"
    recyclable_materials = Material.query.filter(
        Material.can_recycle == True,
        Material.id != material_id  # Excluir el material actual
    ).order_by(Material.name).all()

    return render_template('edit_material.html',
                         material=material,
                         remote_categories=remote_categories,
                         remote_units=remote_units,
                         local_categories=local_categories,
                         recyclable_materials=recyclable_materials)

@app.route('/material/delete/<int:material_id>', methods=['POST'])
@login_required
def delete_material(material_id):
    if current_user.role == 'requisitador':
        return jsonify({'success': False, 'error': 'No tienes permisos para eliminar materiales.'}), 403

    """Eliminar un material"""
    try:
        material = Material.query.get_or_404(material_id)

        # Verificar si el material tiene movimientos de stock
        movements_count = StockMovement.query.filter_by(material_id=material_id).count()

        # Verificar si está en requisiciones
        requests_count = RequestItem.query.filter_by(material_id=material_id).count()

        # Verificar si tiene stock actual
        has_stock = material.current_stock > 0

        # Permitir eliminación solo si no tiene dependencias críticas
        if movements_count > 0 or requests_count > 0 or has_stock:
            warning_messages = []
            if has_stock:
                warning_messages.append(f"Stock actual: {material.current_stock} {material.unit}")
            if movements_count > 0:
                warning_messages.append(f"{movements_count} movimientos de stock")
            if requests_count > 0:
                warning_messages.append(f"{requests_count} requisiciones asociadas")

            return jsonify({
                'success': False,
                'message': f'No se puede eliminar el material. Tiene: {", ".join(warning_messages)}',
                'can_delete': False
            })

        # Si no hay dependencias, proceder con la eliminación
        material_name = material.name
        material_code = material.code

        # Eliminar rollos de tela asociados si existen
        if material.is_fabric_roll:
            FabricRoll.query.filter_by(material_id=material_id).delete()

        # Eliminar el material
        db.session.delete(material)
        db.session.commit()

        # Registrar eliminación en el log
        log_material_change(material_id, current_user.id, f'Material eliminado: {material_name} ({material_code})')

        return jsonify({
            'success': True,
            'message': f'Material {material_name} eliminado exitosamente',
            'redirect_url': url_for('materials')
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error eliminando material {material_id}: {e}")
        return jsonify({
            'success': False,
            'message': f'Error al eliminar material: {str(e)}'
        })

@app.route('/materials/<int:material_id>/add-stock')
@login_required
def add_stock_page(material_id):
    if current_user.role == 'requisitador':
        flash('No tienes permisos para agregar stock.', 'danger')
        return redirect(url_for('materials'))

    """Página para agregar stock a un material"""
    material = Material.query.get_or_404(material_id)
    return render_template('add_stock.html', material=material)


@app.route('/materials/<int:material_id>/add-stock', methods=['POST'])
@login_required
def add_stock_api(material_id):
    if current_user.role == 'requisitador':
        return jsonify({'success': False, 'message': 'No tienes permisos para agregar stock.'}), 403

    """Procesar entrada de stock a un material"""
    try:
        material = Material.query.get_or_404(material_id)

        quantity = float(request.form.get('quantity', 0))
        movement_type = request.form.get('movement_type', 'entrada')
        fp_code = request.form.get('fp_code', '').strip()
        notes = request.form.get('notes', '').strip()
        proveedor = request.form.get('proveedor', '').strip()
        documento = request.form.get('documento', '').strip()

        if quantity <= 0:
            flash('La cantidad debe ser mayor a 0', 'error')
            return redirect(url_for('add_stock_page', material_id=material_id))

        # Construir notas completas
        full_notes = []
        if proveedor:
            full_notes.append(f"Proveedor: {proveedor}")
        if documento:
            full_notes.append(f"Doc: {documento}")
        if notes:
            full_notes.append(notes)

        # Crear movimiento de stock
        movement = StockMovement(
            material_id=material_id,
            movement_type=movement_type,
            quantity=quantity,
            fp_code=fp_code if fp_code else None,
            user_id=current_user.id,
            notes=' | '.join(full_notes) if full_notes else None,
            created_at=now_mx(),
            fecha=now_mx().date(),
            hora=now_mx().time()
        )

        # Actualizar stock del material
        material.current_stock += quantity
        material.last_movement = now_mx()

        db.session.add(movement)
        db.session.commit()

        flash(f'Entrada registrada: +{quantity} {material.unit} de {material.name}', 'success')
        return redirect(url_for('materials'))

    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar entrada: {str(e)}', 'error')
        return redirect(url_for('add_stock_page', material_id=material_id))


@app.route('/api/materials/<int:material_id>/adjust-stock', methods=['POST'])
@login_required
def adjust_material_stock(material_id):
    """Ajuste manual de inventario - solo admins.

    Fija el stock del material en la cantidad contada físicamente y deja
    registro con movement_type='ajuste'. El movimiento guarda la diferencia
    aplicada en 'quantity' y el stock previo en 'previous_stock', de modo que
    el stock resultante siempre se puede reconstruir.
    """
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Solo los administradores pueden ajustar el stock.'}), 403

    material = Material.query.get_or_404(material_id)
    data = request.get_json(silent=True) or request.form

    raw_stock = str(data.get('new_stock', '')).strip()
    reason    = (data.get('reason') or '').strip()
    area      = (data.get('area') or '').strip()

    if not raw_stock:
        return jsonify({'success': False, 'message': 'Indique la nueva cantidad de stock.'}), 400
    try:
        new_stock = round(float(raw_stock.replace(',', '.')), 4)
    except ValueError:
        return jsonify({'success': False, 'message': 'La nueva cantidad debe ser un número válido.'}), 400
    if new_stock < 0:
        return jsonify({'success': False, 'message': 'La nueva cantidad no puede ser negativa.'}), 400
    if not reason:
        return jsonify({'success': False, 'message': 'Indique el motivo del ajuste.'}), 400

    previous_stock = round(material.current_stock or 0, 4)
    difference = round(new_stock - previous_stock, 4)
    if difference == 0:
        return jsonify({
            'success': False,
            'message': f'El material ya tiene {previous_stock} {material.unit}. No hay nada que ajustar.'
        }), 400

    try:
        now = now_mx()
        idm = f"AJU-{now.strftime('%y%m%d')}-{StockMovement.query.count() + 1:04d}"

        movement = StockMovement(
            idm=idm,
            material_id=material.id,
            movement_type='ajuste',
            quantity=difference,             # diferencia aplicada (+/-)
            previous_stock=previous_stock,   # stock antes del ajuste
            unit_cost=material.unit_cost,
            reference_type='ajuste',
            user_id=current_user.id,
            personal=(current_user.full_name or current_user.username)[:100],
            area=area[:100] if area else None,
            fecha=now.date(),
            hora=now.time(),
            created_at=now,
            notes=(f'Ajuste de inventario: {previous_stock} → {new_stock} {material.unit} '
                   f'({"+" if difference > 0 else ""}{difference}). Motivo: {reason}')
        )
        db.session.add(movement)

        material.current_stock = new_stock
        material.last_movement = now

        log_change('material', material.id, 'UPDATE',
                   {'current_stock': (previous_stock, new_stock)},
                   notes=f'Ajuste manual de inventario ({idm}). Motivo: {reason}')

        db.session.commit()

        return jsonify({
            'success': True,
            'message': (f'Stock ajustado: {material.name} pasó de {previous_stock} a '
                        f'{new_stock} {material.unit} ({"+" if difference > 0 else ""}{difference}).'),
            'movement_id': movement.id,
            'previous_stock': previous_stock,
            'new_stock': new_stock,
            'difference': difference
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error ajustando stock del material {material_id}: {e}")
        return jsonify({'success': False, 'message': f'Error al ajustar el stock: {str(e)}'}), 500


@app.route('/api/materials/<int:material_id>/details')
@login_required
def get_material_details(material_id):
    """API para obtener detalles de un material - VERSIÓN SEGURA SIN UPDATED_AT"""
    try:
        material = Material.query.get_or_404(material_id)

        # Calcular estadísticas
        total_movements = StockMovement.query.filter_by(material_id=material_id).count()
        last_movement = StockMovement.query.filter_by(material_id=material_id)\
                                           .order_by(StockMovement.created_at.desc()).first()

        # Movimientos de los últimos 30 días
        thirty_days_ago = now_mx() - timedelta(days=30)
        recent_entries = StockMovement.query.filter(
            StockMovement.material_id == material_id,
            StockMovement.movement_type == 'entrada',
            StockMovement.created_at >= thirty_days_ago
        ).count()

        recent_exits = StockMovement.query.filter(
            StockMovement.material_id == material_id,
            StockMovement.movement_type == 'salida',
            StockMovement.created_at >= thirty_days_ago
        ).count()

        # Calcular valor total
        total_value = (material.current_stock * (material.unit_cost or 0))

        # Estado del stock - CONSIDERAR MIN/MAX = 0
        if material.min_stock > 0 and material.current_stock <= material.min_stock:
            stock_status = {'status': 'critical', 'label': 'Crítico', 'class': 'danger'}
        elif material.max_stock > 0 and material.current_stock >= material.max_stock:
            stock_status = {'status': 'high', 'label': 'Alto', 'class': 'warning'}
        else:
            stock_status = {'status': 'normal', 'label': 'Normal', 'class': 'success'}

        # ✅ Preparar datos CON MANEJO SEGURO de atributos que pueden no existir
        material_data = {
            'id': material.id,
            'code': material.code,
            'name': material.name,
            'description': getattr(material, 'description', None) or '',
            'category': getattr(material, 'category', None) or '',
            'unit': material.unit,
            'current_stock': material.current_stock,
            'min_stock': material.min_stock,
            'max_stock': material.max_stock,
            'unit_cost': material.unit_cost or 0,
            'total_value': round(total_value, 2),
            'is_fabric_roll': getattr(material, 'is_fabric_roll', False),
            'can_recycle': getattr(material, 'can_recycle', False),
            'can_reuse': getattr(material, 'can_reuse', False),
            'is_consumible': getattr(material, 'is_consumible', False),
            'stock_status': stock_status,
            'last_movement': last_movement.created_at.isoformat() if last_movement else None,
            'total_movements': total_movements,
            'recent_entries': recent_entries,
            'recent_exits': recent_exits,
            'created_at': material.created_at.isoformat() if hasattr(material, 'created_at') and material.created_at else None,
            # ✅ NO incluir updated_at si no existe
        }

        return jsonify({
            'success': True,
            'material': material_data
        })

    except Exception as e:
        app.logger.error(f"Error en get_material_details: {str(e)}")
        import traceback
        app.logger.error(traceback.format_exc())
        return jsonify({
            'success': False,
            'message': f'Error al obtener detalles: {str(e)}'
        }), 500

def log_material_change(material_id, user_id, action_description):
    """Registrar cambios en materiales para auditoría"""
    try:
        # Crear un movimiento especial para auditoría
        log_entry = StockMovement(
            material_id=material_id,
            movement_type='sistema',
            quantity=0,
            reference_type='auditoria',
            user_id=user_id,
            notes=action_description
        )
        db.session.add(log_entry)
        db.session.commit()
    except Exception as e:
        app.logger.error(f"Error registrando cambio de material: {e}")
        # No fallar si no se puede registrar el log

@app.route('/api/materials/<int:material_id>/history')
@login_required
def get_material_history(material_id):
    """Obtener historial de cambios de un material"""
    try:
        material = Material.query.get_or_404(material_id)

        # Obtener movimientos de stock
        movements = StockMovement.query.filter_by(material_id=material_id).order_by(
            StockMovement.created_at.desc()
        ).limit(50).all()

        history_data = []
        for movement in movements:
            history_data.append({
                'id': movement.id,
                'movement_type': movement.movement_type,
                'quantity': movement.quantity,
                'date': movement.created_at.strftime('%d/%m/%Y %H:%M'),
                'user': movement.user.username,
                'notes': movement.notes or '',
                'reference_type': movement.reference_type,
                'idm': movement.idm,
                'fp_code': movement.fp_code
            })

        return jsonify({
            'success': True,
            'material': {
                'name': material.name,
                'code': material.code
            },
            'history': history_data
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'Error al obtener historial: {str(e)}'
        })

@app.route('/api/materials/<int:material_id>/validate-delete')
@login_required
def validate_material_deletion(material_id):
    """Validar si un material puede ser eliminado"""
    try:
        material = Material.query.get_or_404(material_id)

        # Verificar dependencias
        movements_count = StockMovement.query.filter_by(material_id=material_id).count()
        requests_count = RequestItem.query.filter_by(material_id=material_id).count()
        has_stock = material.current_stock > 0

        warnings = []
        can_delete = True

        if has_stock:
            warnings.append({
                'type': 'stock',
                'message': f'Tiene stock actual de {material.current_stock} {material.unit}',
                'severity': 'high'
            })
            can_delete = False

        if movements_count > 0:
            warnings.append({
                'type': 'movements',
                'message': f'Tiene {movements_count} movimientos de stock registrados',
                'severity': 'medium'
            })

        if requests_count > 0:
            warnings.append({
                'type': 'requests',
                'message': f'Está asociado a {requests_count} requisiciones',
                'severity': 'medium'
            })

        # Si solo tiene movimientos o requisiciones pero no stock, permitir eliminación con advertencia
        if not has_stock and (movements_count > 0 or requests_count > 0):
            can_delete = True

        return jsonify({
            'success': True,
            'can_delete': can_delete,
            'warnings': warnings,
            'material': {
                'name': material.name,
                'code': material.code
            }
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'Error al validar eliminación: {str(e)}'
        })

# Ruta para exportar movimientos actuales
@app.route('/api/stock/movements/export')
@login_required
def export_movements():
    # Obtener parámetros de filtro
    start_date = request.args.get('date_from')
    end_date = request.args.get('date_to')
    movement_type = request.args.get('type')
    material_filter = request.args.get('material')
    area_filter = request.args.get('area')

    # Construir consulta
    query = StockMovement.query.join(Material)

    # El Jefe de Área solo ve salidas y retornos de su área.
    area_propia = area_scope()
    if area_propia:
        query = query.filter(
            func.lower(func.trim(StockMovement.area)) == area_propia.strip().lower(),
            StockMovement.movement_type.in_(('salida', 'retorno')),
        )

    if start_date:
        query = query.filter(StockMovement.created_at >= datetime.strptime(start_date, '%Y-%m-%d'))
    if end_date:
        query = query.filter(StockMovement.created_at <= datetime.strptime(end_date, '%Y-%m-%d'))
    if movement_type:
        query = query.filter(StockMovement.movement_type == movement_type)
    if material_filter:
        query = query.filter(Material.name.contains(material_filter))
    if area_filter:
        query = query.filter(StockMovement.area.contains(area_filter))

    movements = query.order_by(StockMovement.created_at.desc()).all()

    # Obtener nombres de clientes localmente
    fp_codes = set()
    for m in movements:
        if m.fp_code:
            fp_codes.add(m.fp_code)
            
    projects_dict = {}
    if fp_codes:
        projs = Project.query.filter(Project.fp_code.in_(fp_codes)).all()
        for p in projs:
            projects_dict[p.fp_code] = p.name or ''

    # Preparar datos para exportar
    export_data = []
    for movement in movements:
        cliente = projects_dict.get(movement.fp_code, '') if movement.fp_code else ''
        export_data.append({
            'ID': movement.id,
            'IDM': movement.idm or '',
            'Material': movement.material.code,
            'Movimiento': movement.movement_type,
            'Cantidad': movement.quantity,
            'Stock Anterior': movement.previous_stock if movement.previous_stock is not None else '',
            'Stock Nuevo': (round(movement.previous_stock + (movement.quantity or 0), 4)
                            if movement.previous_stock is not None else ''),
            'Rollos': movement.rollos or 0,
            'FP': movement.fp_code or '',
            'Cliente': cliente,
            'Fecha': movement.fecha.strftime('%Y-%m-%d') if movement.fecha else movement.created_at.strftime('%Y-%m-%d'),
            'Hora': movement.hora.strftime('%H:%M') if movement.hora else movement.created_at.strftime('%H:%M'),
            'Solicita/Regresa': movement.requester or '',
            'Usuario': (movement.user.full_name or movement.user.username) if movement.user else '',
            'Atendio': movement.personal or '',
            'Area': movement.area or '',
            'Fecha Creacion': movement.created_at.strftime('%Y-%m-%d %H:%M:%S'),
            'Fecha Modificacion': movement.updated_at.strftime('%Y-%m-%d %H:%M:%S') if movement.updated_at else ''
        })

    # Crear archivo Excel
    df = pd.DataFrame(export_data)
    timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
    filename = f'movimientos_stock_{timestamp}.xlsx'
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

    df.to_excel(filepath, index=False, sheet_name='Movimientos')

    return send_file(filepath, as_attachment=True, download_name=filename)


# Ruta para registrar entrada rápida
@app.route('/api/stock/entry', methods=['POST'])
@login_required
@permission_required('register_movements')
def register_entry():
    if current_user.role == 'requisitador':
        return jsonify({'success': False, 'message': 'No tienes permisos para registrar entradas.'}), 403

    try:
        data = request.form
        material_id = data.get('material_id')
        quantity = round(float(data.get('quantity')), 2)

        material = Material.query.get(material_id)
        if not material:
            return jsonify({'success': False, 'message': 'Material no encontrado.'})

        # Generar IDM único
        last_id = StockMovement.query.count()
        idm = f"ENT-{now_mx().strftime('%y%m%d')}-{last_id + 1:04d}"

        movement = StockMovement(
            idm=idm,
            material_id=material.id,
            movement_type='entrada',
            quantity=quantity,
            rollos=int(data.get('rollos', 0)),
            area=data.get('location') or data.get('area'),
            unit_cost=material.unit_cost, # Costo automático del catálogo
            fecha=now_mx().date(), # Fecha automática
            hora=now_mx().time(), # Hora automática
            personal=current_user.username, # Personal loggeado
            user_id=current_user.id,
            notes=data.get('notes'),
            reference_type='manual'
        )
        db.session.add(movement)

        material.current_stock += quantity
        material.last_movement = now_mx()
        db.session.commit()

        return jsonify({'success': True, 'message': 'Entrada registrada exitosamente.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'})

@app.route('/api/projects/list')
@login_required
def get_projects_list():
    projects = Project.query.order_by(Project.fp_code).all()
    project_list = [{'id': p.id, 'fp_code': p.fp_code, 'name': p.name} for p in projects]
    return jsonify({'projects': project_list})

@app.route('/api/stock/requisitioned-materials')
@login_required
def get_requisitioned_materials():
    """
    Obtiene materiales requisitados para un FP y departamento específico.
    Calcula correctamente:
    - total_requested: suma de quantity_requested de los RequestItem
    - total_supplied: suma de quantity_supplied (lo abastecido en el análisis vs stock)
    - total_delivered: suma de quantity_delivered (lo entregado físicamente)
    - abastecida_pendiente: total_supplied - total_delivered (lo confirmado disponible pero no entregado)
    - max_allowed: min(stock, abastecida_pendiente) — el menor de los dos es el tope
    """
    fp_code = request.args.get('fp_code')
    department = request.args.get('department')

    if not fp_code or not department:
        return jsonify({'success': False, 'materials': []})

    project = Project.query.filter_by(fp_code=fp_code).first()
    if not project:
        return jsonify({'success': False, 'materials': []})

    # Consulta excluyendo materiales de categoría Telas
    items = db.session.query(
        Material.id,
        Material.code,
        Material.name,
        Material.unit,
        Material.current_stock,
        func.sum(RequestItem.quantity_requested).label('total_requested'),
        func.sum(RequestItem.quantity_supplied).label('total_supplied'),
        func.sum(RequestItem.quantity_delivered).label('total_delivered')
    ).join(RequestItem, Material.id == RequestItem.material_id)\
     .join(Request, RequestItem.request_id == Request.id)\
     .filter(
         Request.project_id == project.id,
         Request.department == department,
         ~Material.category.ilike('%tela%'),
         Material.is_fabric_roll == False
     )\
     .group_by(Material.id, Material.code, Material.name, Material.unit, Material.current_stock)\
     .all()

    stock_libre = not get_stock_check_enabled()  # True = sin restriccion de stock

    # El tope de una salida lo define sp_resumen_fp (tercer result set), no la app:
    # así almacén y el procedimiento no pueden discrepar. Si el procedimiento no
    # devuelve ese result set, se usa el cálculo local como respaldo.
    disponibilidad, filas_sp = {'by_id': {}, 'by_code': {}, 'by_name': {}}, []
    if fp_exit_limit_enforced():
        # Con stock libre o salidas libres el tope del procedimiento no manda: si
        # lo aplicara, los materiales sin saldo abastecido desaparecerían del listado.
        try:
            disponibilidad, filas_sp = read_fp_availability(db.engine, fp_code)
        except Exception:
            app.logger.exception('No se pudo leer la disponibilidad de %s con sp_resumen_fp', fp_code)
    usa_sp = bool(disponibilidad['by_id'] or disponibilidad['by_code'] or disponibilidad['by_name'])

    def max_desde_sp(mat_id, code, name):
        if not usa_sp:
            return None
        for clave, mapa in ((mat_id, disponibilidad['by_id']),
                            (str(code or '').strip().casefold(), disponibilidad['by_code']),
                            (str(name or '').strip().casefold(), disponibilidad['by_name'])):
            if clave not in (None, '') and clave in mapa:
                return round(float(mapa[clave]), 2)
        # El procedimiento no lo menciona: no hay nada autorizado para salir.
        return 0.0

    materials_data = []
    for item in items:
        total_requested = round(float(item.total_requested or 0), 2)
        total_supplied  = round(float(item.total_supplied  or 0), 2)
        total_delivered = round(float(item.total_delivered or 0), 2)
        pending_quantity     = round(total_requested - total_delivered, 2)
        abastecida_pendiente = round(max(0, total_supplied - total_delivered), 2)

        tope_sp = max_desde_sp(item.id, item.code, item.name)
        if tope_sp is not None:
            max_allowed = max(0.0, tope_sp)
            visible = max_allowed > 0.001
        else:
            # Respaldo: la regla anterior, basada en lo abastecido pendiente.
            max_allowed = pending_quantity if stock_libre else abastecida_pendiente
            visible = pending_quantity > 0.001 and (stock_libre or abastecida_pendiente > 0.001)

        if visible:
            materials_data.append({
                'id': item.id,
                'code': item.code,
                'name': item.name,
                'unit': item.unit,
                'stock': item.current_stock,
                'pending': pending_quantity,           # total_requested - total_delivered
                'total_requested': total_requested,
                'total_supplied': total_supplied,
                'total_delivered': total_delivered,
                'abastecida_pendiente': abastecida_pendiente,
                'max_allowed': round(max_allowed, 2),  # tope real de la salida
                'max_source': 'sp_resumen_fp' if tope_sp is not None else 'local',
                'stock_libre': stock_libre             # indica al front si hay restriccion
            })

    return jsonify({'success': True, 'materials': materials_data, 'stock_libre': stock_libre,
                    'max_source': 'sp_resumen_fp' if usa_sp else 'local',
                    'availability_rows': len(filas_sp)})


@app.route('/api/stock/consumables-list')
@login_required
def get_consumables_list():
    """Lista de materiales consumibles con stock disponible (o todos si stock es libre), excluyendo Telas."""
    query = Material.query.filter(
        Material.is_consumible == True,
        Material.is_active == True,
        ~Material.category.ilike('%tela%'),
        Material.is_fabric_roll == False
    )
    
    if get_stock_check_enabled():
        query = query.filter(Material.current_stock > 0)
        
    materials = query.order_by(Material.name).all()

    result = [{
        'id': m.id,
        'code': m.code,
        'name': m.name,
        'unit': m.unit,
        'stock': m.current_stock,
        'category': m.category
    } for m in materials]

    return jsonify({'success': True, 'materials': result})


@app.route('/api/stock/all-materials-list')
@login_required
def get_free_exit_materials_list():
    """Lista de TODOS los materiales activos (no telas) para el modo Salida Libre.
    No filtra por stock — permite salidas de materiales con stock negativo o cero.
    Solo disponible cuando free_exit_enabled es True.
    """
    if not get_free_exit_enabled():
        return jsonify({'success': False, 'message': 'Salidas libres no están habilitadas'}), 403

    materials = Material.query.filter(
        Material.is_active == True,
        ~Material.category.ilike('%tela%'),
        Material.is_fabric_roll == False
    ).order_by(Material.name).all()

    result = [{
        'id': m.id,
        'code': m.code,
        'name': m.name,
        'unit': m.unit,
        'stock': m.current_stock or 0,
        'category': m.category
    } for m in materials]

    return jsonify({'success': True, 'materials': result})




@app.route('/api/materials/<int:material_id>/recycled-options')
@login_required
def get_recycled_options(material_id):
    """Obtiene materiales reciclados vinculados a un material original."""
    recycled = Material.query.filter_by(recycled_from_id=material_id).all()
    result = [{
        'id': m.id,
        'code': m.code,
        'name': m.name,
        'unit': m.unit,
        'stock': m.current_stock
    } for m in recycled]
    return jsonify({'success': True, 'materials': result})


@app.route('/api/stock/exit', methods=['POST'])
@login_required
@permission_required('register_movements')
def register_exit():
    if current_user.role == 'requisitador':
        return jsonify({'success': False, 'message': 'No tienes permisos para registrar salidas.'}), 403

    """
    Registra una salida de material.
    Ahora usa 'department' en lugar de 'area'
    """
    try:
        data = request.form
        material_id = data.get('material_id')
        quantity = float(data.get('quantity'))
        fp_code = data.get('fp_code')
        department = data.get('department')

        print(f"🔍 Registro de salida:")
        print(f"   Material ID: {material_id}")
        print(f"   Cantidad: {quantity}")
        print(f"   FP: {fp_code}")
        print(f"   Departamento: {department}")

        material = Material.query.get(material_id)
        if not material:
            return jsonify({'success': False, 'message': 'Material no encontrado.'})

        # Tope autorizado por sp_resumen_fp para este FP y material. En modo
        # Salida Libre no se aplica: ese toggle existe para poder sacar material
        # sin las restricciones de la requisición.
        tope = fp_exit_limit(fp_code, material) if fp_exit_limit_enforced() else None
        if tope is not None and quantity > tope + 0.001:
            return jsonify({
                'success': False,
                'message': (f'La salida excede lo autorizado para {fp_code}. '
                            f'Máximo: {tope:g} {material.unit}')
            })

        # Solo bloquear si la validación de stock está activada en la configuración
        if get_stock_check_enabled() and quantity > material.current_stock:
            return jsonify({
                'success': False,
                'message': f'Stock insuficiente. Disponible: {material.current_stock} {material.unit}'
            })

        # Generar IDM único para la salida
        last_id = StockMovement.query.count()
        idm = f"SAL-{now_mx().strftime('%y%m%d')}-{last_id + 1:04d}"

        movement = StockMovement(
            idm=idm,
            material_id=material.id,
            movement_type='salida',
            quantity=quantity,
            fp_code=fp_code,
            area=department,  # ✅ Guardar el department en el campo area
            fecha=now_mx().date(),
            hora=now_mx().time(),
            personal=current_user.username,
            requester=((data.get('requester') or '').strip()
                       or requester_from_notes(f"Solicitante: {data.get('requester', '')}.")),
            user_id=current_user.id,
            notes=f"Solicitante: {data.get('requester', 'N/A')}. {data.get('notes', '')}",
            reference_type='requisicion'
        )

        db.session.add(movement)

        # Actualizar stock del material
        material.current_stock -= quantity
        material.last_movement = now_mx()

        # Actualizar quantity_delivered en RequestItem
        project = Project.query.filter_by(fp_code=fp_code).first()
        if project:
            req_item = db.session.query(RequestItem)\
                .join(Request)\
                .filter(
                    Request.project_id == project.id,
                    Request.department == department,
                    RequestItem.material_id == material.id
                )\
                .first()

            if req_item:
                req_item.quantity_delivered = (req_item.quantity_delivered or 0) + quantity
                print(f"✅ Actualizado RequestItem - Cantidad entregada: {req_item.quantity_delivered}")

        db.session.commit()
        print(f"✅ Salida registrada exitosamente: {idm}")

        return jsonify({
            'success': True,
            'message': 'Salida registrada exitosamente.',
            'idm': idm
        })

    except Exception as e:
        db.session.rollback()
        print(f"❌ Error en register_exit: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'})
@app.route('/api/stock/pending-return-by-fp')
@login_required
def get_pending_return_by_fp():
    """Materiales que pueden regresar al almacén en un retorno general.

    Incluye todo lo requisitado para el FP, no solo lo que ya tuvo salida: puede
    haber material entregado fuera del sistema o requisitado que nunca se usó.
    'pending_quantity' es lo que todavía no regresa (salidas menos retornos) y
    sirve de sugerencia, no de tope.
    """
    fp_code = request.args.get('fp_code')
    if not fp_code:
        return jsonify({'materials': []})

    proyecto = Project.query.filter_by(fp_code=fp_code).first()

    # Salidas y retornos ya registrados para el proyecto
    salidas = db.session.query(
        StockMovement.material_id,
        func.sum(StockMovement.quantity).label('total_out')
    ).filter_by(fp_code=fp_code, movement_type='salida').group_by(StockMovement.material_id).all()
    retornos = db.session.query(
        StockMovement.material_id,
        func.sum(StockMovement.quantity).label('total_in')
    ).filter_by(fp_code=fp_code, movement_type='retorno').group_by(StockMovement.material_id).all()

    salidas_por_material  = {m_id: float(total or 0) for m_id, total in salidas}
    retornos_por_material = {m_id: float(total or 0) for m_id, total in retornos}

    # Todo lo requisitado para el proyecto
    requisitado = {}
    if proyecto:
        filas = db.session.query(
            RequestItem.material_id,
            func.sum(RequestItem.quantity_requested).label('req'),
            func.sum(RequestItem.quantity_delivered).label('ent'),
        ).join(Request, RequestItem.request_id == Request.id)\
         .filter(Request.project_id == proyecto.id,
                 RequestItem.material_id.isnot(None),
                 RequestItem.item_status != 'cancelado')\
         .group_by(RequestItem.material_id).all()
        requisitado = {m_id: (float(r or 0), float(e or 0)) for m_id, r, e in filas}

    ids = set(salidas_por_material) | set(requisitado)
    if not ids:
        return jsonify({'materials': []})

    materiales = Material.query.filter(Material.id.in_(ids)).all()

    # Medidas recicladas disponibles por material de origen, para el flujo de reciclaje.
    reciclados = Material.query.filter(Material.recycled_from_id.in_(ids)).all()
    reciclados_por_origen = {}
    for r in reciclados:
        reciclados_por_origen.setdefault(r.recycled_from_id, []).append(
            {'id': r.id, 'code': r.code, 'name': r.name, 'unit': r.unit}
        )

    result = []
    for mat in materiales:
        salido   = salidas_por_material.get(mat.id, 0)
        retornado = retornos_por_material.get(mat.id, 0)
        req_qty, entregado = requisitado.get(mat.id, (0, 0))
        pendiente = round(salido - retornado, 4)
        result.append({
            'id': mat.id,
            'code': mat.code,
            'name': mat.name,
            'unit': mat.unit,
            'pending_quantity': max(pendiente, 0),
            'total_out': round(salido, 4),
            'total_returned': round(retornado, 4),
            'requested': round(req_qty, 4),
            'delivered': round(entregado, 4),
            'has_movements': salido > 0,
            'can_reuse': bool(mat.can_reuse),
            'can_recycle': bool(mat.can_recycle),
            'recycled_options': reciclados_por_origen.get(mat.id, []),
        })

    # Primero lo que tiene salidas pendientes de regresar, luego el resto.
    result.sort(key=lambda m: (-m['pending_quantity'], m['name'].casefold()))
    return jsonify({'materials': result})


# Agregar estas rutas a tu archivo principal de rutas (app.py o routes.py)

@app.route('/api/employees/active')
@login_required
def get_active_employees():
    """Obtener lista de empleados activos para el dropdown"""
    try:
        # ✅ Usar la clase RemoteDatabase en lugar de db.session
        employees = remote_db.get_empleados_activos()

        if not employees:
            return jsonify({
                'success': False,
                'message': 'No se encontraron empleados activos',
                'employees': []
            })

        # Formatear respuesta
        employees_data = []
        for emp in employees:
            if emp.get('id') and emp.get('nombre'):
                employees_data.append({
                    'id': emp['id'],
                    'nombre': emp['nombre']
                })

        return jsonify({
            'success': True,
            'employees': employees_data
        })

    except Exception as e:
        app.logger.error(f"Error obteniendo empleados activos: {str(e)}")
        return jsonify({
            'success': False,
            'message': f'Error al obtener empleados: {str(e)}',
            'employees': []
        })


@app.route('/api/user/fullname')
@login_required
def get_current_user_fullname():
    """Obtener nombre completo del usuario actual desde la base de datos remota"""
    try:
        # ✅ Buscar el empleado en la base remota usando el employee_id vinculado al usuario
        # current_user.employee_id es la FK a AD17_RH.empleados_activos
        # (current_user.id es el PK local de la tabla users, NO el ID del empleado)
        emp_id = current_user.employee_id

        if emp_id:
            empleado = remote_db.get_empleado_by_id(emp_id)
        else:
            empleado = None

        if empleado and empleado.get('nombre'):
            fullname = empleado['nombre']
        elif current_user.employee_name:
            # Fallback: usar el nombre cacheado en la columna employee_name
            fullname = current_user.employee_name
        else:
            # Último recurso: username
            app.logger.warning(f"No se encontró empleado con employee_id={emp_id} para user {current_user.id}, usando username")
            fullname = current_user.username

        return jsonify({
            'success': True,
            'fullname': fullname
        })

    except Exception as e:
        app.logger.error(f"Error obteniendo nombre completo: {str(e)}")
        return jsonify({
            'success': True,
            'fullname': current_user.username
        })

@app.route('/api/stock/exit-multiple', methods=['POST'])
@login_required
@permission_required('register_movements')
def register_exit_multiple():
    if current_user.role == 'requisitador':
        return jsonify({'success': False, 'message': 'No tienes permisos para registrar salidas.'}), 403

    """
    Registra múltiples salidas de material en una sola operación.
    Soporta salidas de consumibles sin requisición (is_consumable_exit=True).
    """
    try:
        data = request.get_json()

        fp_code = data.get('fp_code')
        department = data.get('department')
        area_libre = data.get('area_libre', '')  # Área destino en modo Salida Libre
        requester_id = data.get('requester_id')
        requester_name = data.get('requester_name')
        deliverer_name = data.get('deliverer_name')
        notes = data.get('notes', '')
        materials = data.get('materials', [])
        is_consumable_exit = data.get('is_consumable_exit', False)
        is_free_exit = data.get('is_free_exit', False)

        # Las salidas de consumible no pasan por requisición/proyecto: se
        # asignan siempre al FP administrativo para no perder trazabilidad.
        if is_consumable_exit:
            fp_code = '0'
            department = 'Administrativo'

        # Determinar el área a almacenar en el movimiento
        movement_area = area_libre if is_free_exit else department

        if not materials or len(materials) == 0:
            return jsonify({
                'success': False,
                'message': 'Debe agregar al menos un material'
            })

        # Validar que el proyecto existe (si se proporcionó FP o si es libre)
        project = None
        if fp_code:
            if not is_consumable_exit:
                project = Project.query.filter_by(fp_code=fp_code).first()
                if not project:
                    return jsonify({
                        'success': False,
                        'message': 'Proyecto no encontrado'
                    })
        elif not is_consumable_exit:
            # Si no es consumible y no tiene fp_code, error (libre y regular requieren FP)
            return jsonify({
                'success': False,
                'message': 'El proyecto (FP) es obligatorio para esta salida'
            })

        movements_created = []
        errors = []

        # Tope autorizado por sp_resumen_fp. Solo aplica a una salida contra
        # requisición: los consumibles no pasan por una (van al FP administrativo
        # '0', que el procedimiento no conoce), la salida libre existe justamente
        # para saltarse ese límite, y el modo Salida Libre global lo desactiva
        # para todas. Sin esta guarda el tope quedaba en 0 y bloqueaba la salida.
        aplica_tope_fp = fp_exit_limit_enforced() and not (is_consumable_exit or is_free_exit)
        topes_fp = {}
        if aplica_tope_fp:
            try:
                indices_fp, _ = read_fp_availability(db.engine, fp_code)
                if indices_fp['by_id'] or indices_fp['by_code'] or indices_fp['by_name']:
                    topes_fp = indices_fp
            except Exception:
                app.logger.exception('No se pudo leer el tope de salida de %s con sp_resumen_fp', fp_code)
        restante_fp = {}

        def tope_autorizado(mat):
            """Tope vivo del material en esta salida, o None si no aplica."""
            if not topes_fp:
                return None
            if mat.id in restante_fp:
                return restante_fp[mat.id]
            for clave, mapa in ((mat.id, topes_fp['by_id']),
                                (str(mat.code or '').strip().casefold(), topes_fp['by_code']),
                                (str(mat.name or '').strip().casefold(), topes_fp['by_name'])):
                if clave not in (None, '') and clave in mapa:
                    restante_fp[mat.id] = max(0.0, float(mapa[clave]))
                    return restante_fp[mat.id]
            restante_fp[mat.id] = 0.0
            return 0.0

        # Procesar cada material
        for item in materials:
            try:
                material_id = item.get('material_id')
                quantity = round(float(item.get('quantity')), 2)

                material = Material.query.get(material_id)
                if not material:
                    errors.append(f"Material ID {material_id} no encontrado")
                    continue

                tope = tope_autorizado(material)
                if tope is not None and quantity > tope + 0.001:
                    errors.append(
                        f"{material.code}: excede lo autorizado para {fp_code}. "
                        f"Máximo: {tope:.2f} {material.unit}"
                    )
                    continue

                if is_consumable_exit or is_free_exit:
                    # Salida de consumible o libre:
                    # Solo validar contra stock si el toggle de stock ESTÁ activo Y el modo libre NO está activo
                    skip_stock_check = get_free_exit_enabled() or not get_stock_check_enabled()
                    if not skip_stock_check and quantity > material.current_stock + 0.001:
                        errors.append(
                            f"{material.code}: Stock insuficiente. "
                            f"Disponible: {material.current_stock} {material.unit}"
                        )
                        continue
                    # Descontar directamente del stock
                    material.current_stock -= quantity
                    material.last_movement = now_mx()
                else:
                    # Salida normal: calcular abastecida_pendiente desde quantity_supplied
                    req_items = db.session.query(RequestItem)\
                        .join(Request)\
                        .filter(
                            Request.project_id == project.id,
                            Request.department == department,
                            RequestItem.material_id == material.id
                        )\
                        .all()

                    total_supplied = round(sum((ri.quantity_supplied or 0) for ri in req_items), 2)
                    total_delivered_so_far = round(sum((ri.quantity_delivered or 0) for ri in req_items), 2)
                    abastecida_pendiente = round(max(0, total_supplied - total_delivered_so_far), 2)

                    # Validar solo si el toggle está activo
                    if get_stock_check_enabled():
                        max_allowed = min(material.current_stock, abastecida_pendiente)
                        if quantity > max_allowed + 0.001:
                            if material.current_stock < abastecida_pendiente:
                                errors.append(
                                    f"{material.code}: Stock insuficiente. "
                                    f"Disponible: {material.current_stock:.2f} {material.unit}, "
                                    f"Abastecido pendiente: {abastecida_pendiente:.2f} {material.unit}"
                                )
                            else:
                                errors.append(
                                    f"{material.code}: Cantidad excede abastecido pendiente. "
                                    f"Abastecido pendiente: {abastecida_pendiente:.2f} {material.unit}, "
                                    f"Stock: {material.current_stock:.2f} {material.unit}"
                                )
                            continue

                    # Descontar del stock
                    material.current_stock -= quantity
                    material.last_movement = now_mx()

                    # Actualizar quantity_delivered en RequestItem
                    if req_items:
                        req_items[0].quantity_delivered = (req_items[0].quantity_delivered or 0) + quantity

                # La línea pasó: descontar del tope para las siguientes del mismo material
                if tope is not None:
                    restante_fp[material.id] = max(0.0, tope - quantity)

                # Generar IDM único
                last_id = StockMovement.query.count()
                idm = f"SAL-{now_mx().strftime('%y%m%d')}-{last_id + 1:04d}"

                if is_free_exit:
                    notes_prefix = f"Salida Libre. Solicitante: {requester_name}. "
                    ref_type = 'libre'
                elif is_consumable_exit:
                    notes_prefix = "Consumible. "
                    ref_type = 'consumible'
                else:
                    notes_prefix = f"Solicitante: {requester_name}. "
                    ref_type = 'requisicion'

                # Crear movimiento
                movement = StockMovement(
                    idm=idm,
                    material_id=material.id,
                    movement_type='salida',
                    quantity=quantity,
                    fp_code=fp_code,
                    area=movement_area,
                    fecha=now_mx().date(),
                    hora=now_mx().time(),
                    personal=deliverer_name,
                    requester=((requester_name or '').strip()
                               or requester_from_notes(f"{notes_prefix}{notes}")),
                    user_id=current_user.id,
                    notes=f"{notes_prefix}{notes}",
                    reference_type=ref_type
                )

                db.session.add(movement)

                movements_created.append({
                    'idm': idm,
                    'material': material.code,
                    'quantity': quantity
                })

            except Exception as e:
                errors.append(f"Error procesando material {item.get('material_id')}: {str(e)}")
                continue


        # Commit si hay al menos un movimiento exitoso
        if movements_created:
            db.session.commit()

            message = f"Se registraron {len(movements_created)} salida(s) exitosamente."
            if errors:
                message += f" {len(errors)} error(es): {'; '.join(errors[:3])}"

            return jsonify({
                'success': True,
                'message': message,
                'movements': movements_created,
                'errors': errors
            })
        else:
            db.session.rollback()
            return jsonify({
                'success': False,
                'message': 'No se pudo registrar ninguna salida',
                'errors': errors
            })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f"Error en register_exit_multiple: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': f'Error: {str(e)}'
        })


@app.route('/api/stock/material-pending-quantity')
@login_required
def get_material_pending_quantity():
    """
    Obtiene la cantidad pendiente de entregar para un material específico
    en un proyecto y departamento
    """
    try:
        material_id = request.args.get('material_id')
        fp_code = request.args.get('fp_code')
        department = request.args.get('department')

        if not all([material_id, fp_code, department]):
            return jsonify({
                'success': False,
                'message': 'Parámetros incompletos'
            })

        project = Project.query.filter_by(fp_code=fp_code).first()
        if not project:
            return jsonify({
                'success': False,
                'message': 'Proyecto no encontrado'
            })

        # Obtener cantidad requisitada y entregada
        req_item = db.session.query(RequestItem)\
            .join(Request)\
            .filter(
                Request.project_id == project.id,
                Request.department == department,
                RequestItem.material_id == material_id
            )\
            .first()

        if not req_item:
            return jsonify({
                'success': False,
                'message': 'No se encontró requisición para este material'
            })

        pending = req_item.quantity_requested - (req_item.quantity_delivered or 0)

        # Obtener info del material para la unidad
        material = Material.query.get(material_id)

        return jsonify({
            'success': True,
            'pending': pending,
            'unit': material.unit if material else '',
            'unit_symbol': material.unit if material else '',
            'requested': req_item.quantity_requested,
            'delivered': req_item.quantity_delivered or 0
        })

    except Exception as e:
        return jsonify({
            'success': False,
            'message': f'Error: {str(e)}'
        })


# No olvides importar text de sqlalchemy

# Ruta para registrar retorno completo
@app.route('/api/stock/return', methods=['POST'])
@login_required
def register_return():
    """Retorno general de material de un proyecto.

    - Reutilizable → movimiento 'retorno' que suma al stock del material original.
      Si se indica un área, el retorno queda bajo esa área y el material puede
      volver a salir para ese mismo proyecto.
    - Reciclable  → movimiento 'entrada' por cada medida reciclada, con el FP
      original, que suma al stock del material reciclado (no al original).
    - Desecho     → se registra el retorno pero no regresa nada al inventario.
    """
    if current_user.role == 'requisitador':
        return jsonify({'success': False, 'message': 'No tienes permisos para registrar retornos.'}), 403

    try:
        fp_code     = (request.form.get('fp_code') or '').strip()
        material_id = request.form.get('material_id', type=int)
        condition   = (request.form.get('condition_on_return') or '').strip()
        area        = (request.form.get('area') or '').strip()
        notes       = (request.form.get('notes') or '').strip()
        # Quién entrega el material de vuelta: la contraparte del movimiento.
        returned_by = (request.form.get('returned_by') or '').strip()

        if not fp_code or not material_id:
            return jsonify({'success': False, 'message': 'Proyecto y material son obligatorios'})
        if condition not in ('reutilizable', 'reciclable', 'desecho'):
            return jsonify({'success': False, 'message': 'Condición de retorno inválida'})

        material = Material.query.get(material_id)
        if not material:
            return jsonify({'success': False, 'message': 'Material no encontrado'})

        project = Project.query.filter_by(fp_code=fp_code).first()
        if not project:
            return jsonify({'success': False, 'message': f'Proyecto {fp_code} no encontrado'})

        # --- Líneas de reciclaje: material reciclado + cantidad ---
        lineas_reciclaje = []
        if condition == 'reciclable':
            for clave in request.form:
                if not clave.startswith('recycle_material_'):
                    continue
                indice = clave.rsplit('_', 1)[1]
                rec_id  = request.form.get(clave, type=int)
                rec_qty = request.form.get(f'recycle_qty_{indice}', type=float)
                if not rec_id or not rec_qty or rec_qty <= 0:
                    continue
                reciclado = Material.query.get(rec_id)
                if not reciclado:
                    return jsonify({'success': False, 'message': f'Material reciclado {rec_id} no encontrado'})
                lineas_reciclaje.append((reciclado, round(rec_qty, 4)))

            if not lineas_reciclaje:
                return jsonify({'success': False, 'message':
                                'Indique al menos una medida reciclada con su cantidad'})

        # --- Cantidad del retorno ---
        return_quantity = 0.0
        if condition in ('reutilizable', 'desecho'):
            try:
                return_quantity = float(request.form.get('return_quantity') or 0)
            except (ValueError, TypeError):
                return jsonify({'success': False, 'message': 'Cantidad de retorno inválida'})
            if return_quantity <= 0:
                return jsonify({'success': False, 'message': 'La cantidad de retorno debe ser mayor a 0'})
        else:
            # En reciclaje lo que regresa es la suma de las medidas recicladas.
            return_quantity = round(sum(qty for _, qty in lineas_reciclaje), 4)

        ahora = now_mx()
        consecutivo = StockMovement.query.count()
        idm = f"RET-{ahora.strftime('%y%m%d')}-{consecutivo + 1:04d}"

        detalle = f"Condición: {condition}."
        if returned_by:
            detalle += f" Devuelve: {returned_by}."
        if area:
            detalle += f" Área: {area}."
        if notes:
            detalle += f" {notes}"

        return_movement = StockMovement(
            idm=idm,
            material_id=material.id,
            movement_type='retorno',
            quantity=return_quantity,
            fp_code=fp_code,
            fecha=ahora.date(),
            hora=ahora.time(),
            personal=current_user.username,
            requester=returned_by or None,
            # El área deja el retorno disponible bajo esa área para volver a salir.
            area=area or '',
            unit_cost=material.unit_cost,
            reference_type='devolucion',
            condition_on_return=condition,
            user_id=current_user.id,
            notes=detalle
        )
        db.session.add(return_movement)

        # --- Efecto en inventario ---
        if condition == 'reutilizable':
            # Regresa al stock del material original.
            material.current_stock = (material.current_stock or 0) + return_quantity
            material.last_movement = ahora

        elif condition == 'reciclable':
            # No regresa al original: entra como material reciclado, con el FP original.
            for indice, (reciclado, cantidad) in enumerate(lineas_reciclaje, start=1):
                reciclado.current_stock = (reciclado.current_stock or 0) + cantidad
                reciclado.last_movement = ahora
                db.session.add(StockMovement(
                    idm=f"REC-{ahora.strftime('%y%m%d')}-{consecutivo + 1 + indice:04d}",
                    material_id=reciclado.id,
                    movement_type='entrada',
                    quantity=cantidad,
                    fp_code=fp_code,
                    fecha=ahora.date(),
                    hora=ahora.time(),
                    personal=current_user.username,
                    area=area or '',
                    unit_cost=reciclado.unit_cost,
                    reference_type='reciclaje',
                    requester=returned_by or None,
                    user_id=current_user.id,
                    notes=(f'Reciclaje de {material.code} — {material.name} '
                           f'(retorno de {fp_code}). {notes}').strip()
                ))

        # Desecho: se deja constancia del retorno, pero no vuelve al inventario.

        # --- Marcar los renglones de la requisición como retornados ---
        req_items = db.session.query(RequestItem).join(Request).filter(
            Request.project_id == project.id,
            RequestItem.material_id == material.id,
            RequestItem.will_return == True
        ).all()
        if not req_items:
            req_items = db.session.query(RequestItem).join(Request).filter(
                Request.project_id == project.id,
                RequestItem.material_id == material.id
            ).all()
        for ri in req_items:
            ri.item_status = 'retornado'
            ri.actual_return_date = ahora.date()
            recalculate_request_status(ri.request)

        material.last_movement = ahora
        db.session.commit()

        if condition == 'reciclable':
            resumen = ', '.join(f'{qty:g} {m.unit} de {m.name}' for m, qty in lineas_reciclaje)
            mensaje = f'Retorno reciclado registrado: entró {resumen} al inventario.'
        elif condition == 'reutilizable':
            mensaje = (f'Retorno registrado: {return_quantity:g} {material.unit} regresaron al stock de '
                       f'{material.name}' + (f' bajo el área {area}.' if area else '.'))
        else:
            mensaje = f'Retorno por desecho registrado: {return_quantity:g} {material.unit} no regresan al inventario.'

        log_change('stock_movement', return_movement.id, 'CREATE', {},
                   notes=f'Retorno {condition} de {material.code} — FP {fp_code}')
        return jsonify({'success': True, 'message': mensaje})

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al registrar retorno: {str(e)}'})


# Ruta para eliminar movimiento
@app.route('/api/stock/movements/<int:movement_id>', methods=['DELETE'])
@login_required
def delete_movement(movement_id):
    if current_user.role != 'admin':
        return jsonify({'success': False, 'message': 'Permisos insuficientes'})

    try:
        movement = StockMovement.query.get(movement_id)
        if not movement:
            return jsonify({'success': False, 'message': 'Movimiento no encontrado'})

        # Revertir cambios en el stock
        material = movement.material
        if movement.movement_type == 'entrada':
            material.current_stock -= movement.quantity
        elif movement.movement_type == 'salida':
            material.current_stock += movement.quantity
            # Revertir quantity_delivered en el RequestItem asociado (si es de requisición)
            if movement.reference_type == 'requisicion' and movement.fp_code:
                project = Project.query.filter_by(fp_code=movement.fp_code).first()
                if project:
                    department = movement.area  # guardado en campo 'area'
                    req_item = db.session.query(RequestItem)\
                        .join(Request)\
                        .filter(
                            Request.project_id == project.id,
                            Request.department == department,
                            RequestItem.material_id == movement.material_id
                        ).first()
                    if req_item and req_item.quantity_delivered:
                        req_item.quantity_delivered = max(0, (req_item.quantity_delivered or 0) - movement.quantity)
                        # Actualizar status del item si ya no está totalmente entregado
                        if req_item.item_status == 'entregado' and req_item.quantity_delivered < req_item.quantity_requested:
                            req_item.item_status = 'abastecido'
                        recalculate_request_status(req_item.request)
        elif movement.movement_type == 'retorno':
            # Solo el retorno reutilizable sumó al stock del material original.
            # El reciclable entró como material reciclado (movimientos aparte) y
            # el desecho no tocó el inventario.
            if (movement.condition_on_return or 'reutilizable') == 'reutilizable':
                material.current_stock -= movement.quantity
        elif movement.movement_type == 'ajuste':
            # En ajustes 'quantity' es la diferencia aplicada: revertirla
            material.current_stock -= (movement.quantity or 0)

        # Eliminar movimiento
        db.session.delete(movement)
        db.session.commit()

        return jsonify({'success': True, 'message': 'Movimiento eliminado y stock revertido exitosamente'})

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al eliminar movimiento: {str(e)}'})

# Middleware para limpiar archivos temporales
@app.after_request
def cleanup_temp_files(response):
    """Limpia archivos temporales después de cada request"""
    try:
        upload_folder = app.config['UPLOAD_FOLDER']
        if os.path.exists(upload_folder):
            now = now_mx()
            for filename in os.listdir(upload_folder):
                filepath = os.path.join(upload_folder, filename)
                if os.path.isfile(filepath):
                    file_time = datetime.fromtimestamp(os.path.getctime(filepath))
                    if (now - file_time).total_seconds() > 3600:  # 1 hora
                        try:
                            os.remove(filepath)
                        except:
                            pass
    except:
        pass

    return response

def init_db():
    """Inicializar la base de datos con datos de ejemplo"""
    try:
        # Verificar si la base de datos necesita migración
        if not safe_init_db():
            return False

        print("✅ Base de datos inicializada correctamente")

        # Crear usuario administrador por defecto
        if not User.query.filter_by(username='admin').first():
            admin = User(
                username='admin',
                email='admin@empresa.com',
                password_hash=generate_password_hash('admin123'),
                role='admin',
                is_leader=True,
                department='Administración'
            )
            db.session.add(admin)

        # Crear usuarios adicionales de ejemplo
        if not User.query.filter_by(username='operador').first():
            operador = User(
                username='operador',
                email='operador@empresa.com',
                password_hash=generate_password_hash('operador123'),
                role='usuario',
                department='Producción'
            )
            db.session.add(operador)

            lider = User(
                username='lider',
                email='lider@empresa.com',
                password_hash=generate_password_hash('lider123'),
                role='usuario',
                is_leader=True,
                department='Producción'
            )
            db.session.add(lider)

        # Sembrar algunos códigos por rol si no existen
        if not VerificationCode.query.first():
            seeds = [
                ('REQ-AB12CD', 'requisitador'),
                ('ALM-34EF56', 'almacenista'),
                ('ADM-7890AA', 'admin'),
                ('JEF-5678BB', 'jefe_area'),
            ]
            for code, role in seeds:
                db.session.add(VerificationCode(code=code, role=role, expires_at=now_mx()+timedelta(days=90)))
            db.session.commit()


        # Crear proyecto de ejemplo
        if not Project.query.first():
            projects = [
                Project(
                    fp_code='FP-2025-001',
                    name='Proyecto Alpha',
                    delivery_date=datetime(2025, 12, 31).date(),
                    production_start=datetime(2025, 7, 1).date(),
                    assembly_date=datetime(2025, 11, 15).date()
                ),
                Project(
                    fp_code='FP-2025-002',
                    name='Proyecto Beta',
                    delivery_date=datetime(2025, 10, 15).date(),
                    production_start=datetime(2025, 8, 1).date(),
                    assembly_date=datetime(2025, 9, 30).date()
                )
            ]
            for project in projects:
                db.session.add(project)

        # Crear materiales de ejemplo
        if not Material.query.first():
            materials = [
                Material(
                    code='MAT-001',
                    name='Acero Inoxidable 304',
                    unit='kg',
                    category='Metales',
                    description='Acero inoxidable grado 304 para estructuras',
                    min_stock=100,
                    max_stock=1000,
                    unit_cost=15.50,
                    current_stock=0
                ),
                Material(
                    code='MAT-002',
                    name='Tela Algodón 100%',
                    unit='metros',
                    category='Textiles',
                    description='Tela de algodón 100% para vestimenta',
                    min_stock=500,
                    max_stock=2000,
                    unit_cost=8.75,
                    is_fabric_roll=True,
                    current_stock=0
                ),
                Material(
                    code='MAT-003',
                    name='Tornillos M6x20',
                    unit='piezas',
                    category='Ferretería',
                    description='Tornillos de acero M6x20mm',
                    min_stock=1000,
                    max_stock=5000,
                    unit_cost=0.25,
                    can_reuse=True,
                    current_stock=0
                ),
                Material(
                    code='MAT-004',
                    name='Pintura Acrílica Blanca',
                    unit='litros',
                    category='Químicos',
                    description='Pintura acrílica base agua color blanco',
                    min_stock=50,
                    max_stock=200,
                    unit_cost=25.00,
                    current_stock=0
                ),
                Material(
                    code='MAT-005',
                    name='Lámina Aluminio 2mm',
                    unit='metros²',
                    category='Metales',
                    description='Lámina de aluminio calibre 2mm',
                    min_stock=20,
                    max_stock=100,
                    unit_cost=45.00,
                    current_stock=0
                )
            ]
            for material in materials:
                db.session.add(material)

        # Crear algunos movimientos de ejemplo si no existen
        movements_exist = True
        try:
            StockMovement.query.first()
        except:
            movements_exist = False

        if not movements_exist:
            # Buscar materiales y usuario admin
            admin_user = User.query.filter_by(username='admin').first()
            operador_user = User.query.filter_by(username='operador').first()

            if admin_user:
                materials = Material.query.all()

                # Crear entradas iniciales para todos los materiales
                for i, material in enumerate(materials):
                    entrada_ejemplo = StockMovement(
                        idm=f'IDM{str(i+1).zfill(3)}',
                        material_id=material.id,
                        movement_type='entrada',
                        quantity=material.max_stock * 0.6,  # 60% del stock máximo
                        rollos=i+1 if material.is_fabric_roll else 0,
                        fp_code='FP-2025-001',
                        fecha=now_mx().date(),
                        hora=now_mx().time(),
                        personal='María Rodríguez',
                        area='Almacén',
                        unit_cost=material.unit_cost,
                        user_id=admin_user.id,
                        notes=f'Entrada inicial de inventario - {material.name}',
                        reference_type='inventario_inicial'
                    )
                    db.session.add(entrada_ejemplo)

                    # Actualizar stock del material
                    material.current_stock = material.max_stock * 0.6
                    material.last_movement = now_mx()

                # Crear algunas salidas de ejemplo
                if operador_user and len(materials) >= 3:
                    salida1 = StockMovement(
                        idm='IDM101',
                        material_id=materials[0].id,  # Acero
                        movement_type='salida',
                        quantity=50,
                        rollos=0,
                        fp_code='FP-2025-001',
                        fecha=now_mx().date(),
                        hora=now_mx().time(),
                        personal='Carlos López',
                        area='Producción',
                        user_id=operador_user.id,
                        notes='Salida para línea de producción A',
                        reference_type='requisicion'
                    )
                    db.session.add(salida1)
                    materials[0].current_stock -= 50

                    salida2 = StockMovement(
                        idm='IDM102',
                        material_id=materials[1].id,  # Tela
                        movement_type='salida',
                        quantity=25,
                        rollos=1,
                        fp_code='FP-2025-002',
                        fecha=now_mx().date(),
                        hora=now_mx().time(),
                        personal='Ana Martínez',
                        area='Confección',
                        user_id=operador_user.id,
                        notes='Salida para confección de uniformes',
                        reference_type='requisicion'
                    )
                    db.session.add(salida2)
                    materials[1].current_stock -= 25

                    # Crear un retorno de ejemplo
                    retorno1 = StockMovement(
                        idm='RET-IDM101',
                        material_id=materials[0].id,  # Acero
                        movement_type='retorno',
                        quantity=10,
                        rollos=0,
                        fp_code='FP-2025-001',
                        fecha=now_mx().date(),
                        hora=now_mx().time(),
                        personal='Carlos López',
                        area='Producción',
                        user_id=operador_user.id,
                        notes='Retorno de material sobrante - Estado: Buen estado',
                        reference_type='devolucion',
                        reference_id=1  # ID del movimiento de salida
                    )
                    db.session.add(retorno1)
                    materials[0].current_stock += 10

        # Crear algunos rollos de tela de ejemplo
        if not FabricRoll.query.first():
            tela_material = Material.query.filter_by(is_fabric_roll=True).first()
            if tela_material:
                rolls = [
                    FabricRoll(
                        material_id=tela_material.id,
                        roll_number='ROL-001',
                        total_length=100.0,
                        remaining_length=85.0,
                        width=150.0,
                        status='disponible'
                    ),
                    FabricRoll(
                        material_id=tela_material.id,
                        roll_number='ROL-002',
                        total_length=100.0,
                        remaining_length=20.0,
                        width=150.0,
                        status='critico'
                    ),
                    FabricRoll(
                        material_id=tela_material.id,
                        roll_number='ROL-003',
                        total_length=100.0,
                        remaining_length=0.0,
                        width=150.0,
                        status='agotado'
                    )
                ]
                for roll in rolls:
                    db.session.add(roll)

        try:
            db.session.commit()
            init_consumibles_data()

            print("🎉 Base de datos inicializada exitosamente con datos de ejemplo")
            return True
        except Exception as e:
            db.session.rollback()
            print(f"❌ Error al inicializar base de datos: {e}")
            return False

    except Exception as e:
        print(f"❌ Error crítico en inicialización: {e}")
        return False


def init_remote_sync():
    """Sincronización inicial con la base de datos remota"""
    try:
        print("🔄 Iniciando sincronización con base de datos remota...")

        # Sincronizar materiales
        result = sync_materials_from_remote()
        if result['success']:
            print(f"✅ Materiales sincronizados: {result['synced']} nuevos, {result['updated']} actualizados")
        else:
            print(f"❌ Error en sincronización de materiales: {result['error']}")

        # Mostrar estadísticas
        total_local = Material.query.count()
        print(f"📊 Total de materiales locales: {total_local}")

        return True

    except Exception as e:
        print(f"❌ Error en sincronización inicial: {e}")
        return False


# ===== API: LISTA DE EMPLEADOS ACTIVOS (para registro) =====
@app.route('/api/employees')
def api_employees():
    """Devuelve la lista de empleados activos de AD17_RH para el formulario de registro."""
    employees = remote_db.get_empleados_activos()
    # Filtrar empleados que ya tienen cuenta en el sistema
    linked_ids = {u.employee_id for u in User.query.filter(User.employee_id.isnot(None)).all()}
    result = [
        {'id': e['id'], 'nombre': e['nombre'], 'linked': e['id'] in linked_ids}
        for e in employees
    ]
    return jsonify({'success': True, 'employees': result})


@app.route('/register', methods=['GET', 'POST'])
def register():
    if request.method == 'POST':
        username      = request.form.get('username', '').strip()
        email         = request.form.get('email', '').strip().lower()
        password      = request.form.get('password', '').strip()
        selected_role = request.form.get('selected_role', '').strip().lower()
        code_input    = request.form.get('code', '').strip()
        employee_id   = request.form.get('employee_id', type=int)

        # Validaciones base
        if not username or not email or not password or not code_input:
            flash('Todos los campos son obligatorios.', 'danger')
            return redirect(url_for('register'))

        if not employee_id:
            flash('Debes seleccionar tu nombre de la lista de empleados activos.', 'danger')
            return redirect(url_for('register'))

        # Reconstruir código completo
        full_code = _normalize_full_code(selected_role, code_input)

        # 1) Intentar validar contra los códigos fijos (permanentes)
        role_from_code = VALID_CODES.get(full_code)
        db_code_record = None

        # 2) Si no es código fijo, buscar en la tabla verification_code de la BD
        if not role_from_code:
            db_code_record = VerificationCode.query.filter_by(
                code=full_code,
                is_active=True
            ).first()

            if db_code_record:
                if db_code_record.expires_at and db_code_record.expires_at < now_mx():
                    flash('El código de verificación ha expirado. Solicita uno nuevo al administrador.', 'danger')
                    return redirect(url_for('register'))
                role_from_code = db_code_record.role

        if not role_from_code:
            flash('Código de verificación inválido.', 'danger')
            return redirect(url_for('register'))

        # Prevenir duplicados de username/email
        if User.query.filter((User.username == username) | (User.email == email)).first():
            flash('El usuario o correo ya existe.', 'warning')
            return redirect(url_for('register'))

        # Verificar que el empleado no esté ya asociado a otra cuenta
        if User.query.filter_by(employee_id=employee_id).first():
            flash('Este empleado ya tiene una cuenta registrada en el sistema.', 'danger')
            return redirect(url_for('register'))

        # Obtener nombre del empleado desde BD remota
        empleado = remote_db.get_empleado_by_id(employee_id)
        employee_name = empleado['nombre'] if empleado else None

        # Crear usuario
        new_user = User(
            username=username,
            email=email,
            password_hash=generate_password_hash(password),
            role=role_from_code,
            department="General",
            is_leader=True if role_from_code == 'admin' else False,
            employee_id=employee_id,
            employee_name=employee_name
        )
        db.session.add(new_user)
        db.session.flush()

        # Marcar el código de BD como usado (los fijos permanecen activos)
        if db_code_record:
            db_code_record.is_active = False
            db_code_record.used_by = new_user.id

        db.session.commit()

        emp_display = f' ({employee_name})' if employee_name else ''
        if selected_role and selected_role != role_from_code:
            flash(
                f'Usuario "{username}"{emp_display} creado como {role_from_code}. '
                f'(El código no corresponde al rol seleccionado).',
                'warning'
            )
        else:
            flash(f'Usuario "{username}"{emp_display} creado exitosamente como {role_from_code}.', 'success')

        return redirect(url_for('login'))

    # GET: mostrar formulario
    return render_template('register.html')

# Códigos permanentes. Si se agrega un rol hay que darlo de alta aquí y en
# ROLE_PREFIX: la pantalla de Usuarios & Códigos los muestra desde su propia
# lista, así que un código que falte aquí se ve válido pero el registro lo
# rechaza.
VALID_CODES = {
    "REQ-AB12CD": "requisitador",
    "ALM-34EF56": "almacenista",
    "ADM-7890AA": "admin",
    "JEF-5678BB": "jefe_area",
}

# Mapa para reconstruir el código desde el rol elegido en el modal
ROLE_PREFIX = {"requisitador": "REQ", "almacenista": "ALM", "admin": "ADM",
               "jefe_area": "JEF"}

def _normalize_full_code(selected_role: str, code_input: str) -> str:
    """
    Tus templates de registro envían:
      - selected_role = 'requisitador' | 'almacenista' | 'admin'
      - code = 'XXXXXX' (solo sufijo)
    Si el usuario pegó el código completo, lo respetamos.
    Si solo dio sufijo, lo completamos con el prefijo del rol.
    """
    c = (code_input or "").strip().upper()
    if "-" in c and len(c) >= 4:
        return c  # ya viene completo (p.e. REQ-AB12CD)
    prefix = ROLE_PREFIX.get((selected_role or "").strip().lower(), "").upper()
    return f"{prefix}-{c}" if prefix and c else c

@app.route('/admin/verification-codes', methods=['GET','POST'])
@login_required
@role_required('admin')
def manage_verification_codes():
    if request.method == 'POST':
        role = request.form.get('role')
        qty  = int(request.form.get('qty', 1))
        days = int(request.form.get('days', 30))

        if role not in ('requisitador','almacenista','admin'):
            return jsonify({'success': False, 'message': 'Rol inválido'})

        new_codes = []
        for _ in range(qty):
            # Prefijo por rol y token cortito
            prefix = {'requisitador':'REQ','almacenista':'ALM','admin':'ADM'}[role]
            token  = secrets.token_hex(3).upper()  # 6 hex = 3 bytes
            code   = f"{prefix}-{token}"
            vc = VerificationCode(
                code=code,
                role=role,
                expires_at=now_mx()+timedelta(days=days)
            )
            db.session.add(vc)
            new_codes.append(code)
        db.session.commit()
        return jsonify({'success': True, 'codes': new_codes})

    codes = VerificationCode.query.order_by(VerificationCode.created_at.desc()).limit(50).all()
    return render_template('manage_codes.html', codes=codes)


# Función para migrar datos existentes (si es necesario)
def migrate_existing_data():
    """Migra datos existentes para completar las nuevas columnas"""
    with app.app_context():
        try:
            movements = StockMovement.query.filter(
                (StockMovement.fecha.is_(None)) |
                (StockMovement.hora.is_(None))
            ).all()

            for movement in movements:
                if not movement.fecha:
                    movement.fecha = movement.created_at.date()
                if not movement.hora:
                    movement.hora = movement.created_at.time()
                if not movement.personal:
                    movement.personal = movement.user.username
                if not movement.updated_at:
                    movement.updated_at = movement.created_at

            db.session.commit()
            print(f"✅ Migrados {len(movements)} movimientos existentes")
            return True
        except Exception as e:
            db.session.rollback()
            print(f"❌ Error en migración: {e}")
            return False

@app.route('/api/consumibles', methods=['POST'])
@login_required
def create_consumible():
    """Crear un nuevo consumible"""
    try:
        # Verificar si el código ya existe
        existing = Material.query.filter_by(code=request.form['code']).first()
        if existing:
            return jsonify({'success': False, 'message': 'Ya existe un material con ese código'})

        # Validar datos requeridos
        required_fields = ['code', 'name', 'category', 'unit', 'min_stock', 'max_stock']
        for field in required_fields:
            if not request.form.get(field):
                return jsonify({'success': False, 'message': f'El campo {field} es requerido'})

        # Validar que min_stock < max_stock
        min_stock = float(request.form['min_stock'])
        max_stock = float(request.form['max_stock'])
        if min_stock >= max_stock:
            return jsonify({'success': False, 'message': 'El stock máximo debe ser mayor al mínimo'})

        # Crear nuevo consumible
        consumible = Material(
            code=request.form['code'],
            name=request.form['name'],
            description=request.form.get('description', ''),
            unit=request.form['unit'],
            category=request.form['category'],
            current_stock=float(request.form.get('current_stock', 0)),
            min_stock=min_stock,
            max_stock=max_stock,
            unit_cost=float(request.form.get('unit_cost', 0)),
            is_consumible=True,  # Marcar como consumible
            can_recycle=False,   # Los consumibles generalmente no se reciclan
            can_reuse=False      # Los consumibles generalmente no se reutilizan
        )

        db.session.add(consumible)

        # Si tiene stock inicial, crear movimiento de entrada
        initial_stock = float(request.form.get('current_stock', 0))
        if initial_stock > 0:
            movement = StockMovement(
                material_id=consumible.id,
                movement_type='entrada',
                quantity=initial_stock,
                unit_cost=consumible.unit_cost,
                reference_type='stock_inicial',
                user_id=current_user.id,
                notes='Stock inicial al crear consumible'
            )
            db.session.add(movement)
            consumible.last_movement = now_mx()

        db.session.commit()

        return jsonify({
            'success': True,
            'message': 'Consumible creado exitosamente',
            'consumible_id': consumible.id
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al crear consumible: {str(e)}'})

@app.route('/api/consumibles/add-stock', methods=['POST'])
@login_required
def add_consumible_stock():
    """Agregar stock a un consumible"""
    try:
        material_id = request.form.get('material_id')
        quantity = float(request.form.get('quantity', 0))
        unit_cost = float(request.form.get('unit_cost', 0))
        reason = request.form.get('reason')
        notes = request.form.get('notes', '')

        if not material_id or quantity <= 0:
            return jsonify({'success': False, 'message': 'Datos inválidos'})

        # Buscar el consumible
        consumible = Material.query.filter_by(id=material_id, is_consumible=True).first()
        if not consumible:
            return jsonify({'success': False, 'message': 'Consumible no encontrado'})

        # Actualizar stock
        consumible.current_stock += quantity
        consumible.last_movement = now_mx()

        # Actualizar costo unitario si se proporciona
        if unit_cost > 0:
            consumible.unit_cost = unit_cost

        # Crear movimiento de stock
        movement = StockMovement(
            material_id=material_id,
            movement_type='entrada',
            quantity=quantity,
            unit_cost=unit_cost if unit_cost > 0 else consumible.unit_cost,
            reference_type=reason,
            user_id=current_user.id,
            notes=f'Agregación de stock - {reason}: {notes}'
        )

        db.session.add(movement)
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Stock agregado exitosamente. Nuevo stock: {consumible.current_stock} {consumible.unit}',
            'new_stock': consumible.current_stock
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al agregar stock: {str(e)}'})

@app.route('/api/consumibles/consume', methods=['POST'])
@login_required
def consume_stock():
    """Consumir stock de un consumible"""
    try:
        material_id = request.form.get('material_id')
        quantity = float(request.form.get('quantity', 0))
        department = request.form.get('department')
        reason = request.form.get('reason')
        notes = request.form.get('notes', '')

        if not material_id or quantity <= 0:
            return jsonify({'success': False, 'message': 'Datos inválidos'})

        # Buscar el consumible
        consumible = Material.query.filter_by(id=material_id, is_consumible=True).first()
        if not consumible:
            return jsonify({'success': False, 'message': 'Consumible no encontrado'})

        # Verificar stock disponible
        if consumible.current_stock < quantity:
            return jsonify({
                'success': False,
                'message': f'Stock insuficiente. Disponible: {consumible.current_stock} {consumible.unit}'
            })

        # Actualizar stock
        consumible.current_stock -= quantity
        consumible.last_movement = now_mx()

        # Crear movimiento de stock
        movement = StockMovement(
            material_id=material_id,
            movement_type='salida',
            quantity=quantity,
            unit_cost=consumible.unit_cost,
            reference_type='consumo',
            user_id=current_user.id,
            notes=f'Consumo - {department} - {reason}: {notes}'
        )

        db.session.add(movement)

        # Verificar si necesita alerta de stock bajo
        alert_message = ""
        if consumible.current_stock <= consumible.min_stock:
            alert_message = f" ⚠️ ALERTA: Stock crítico ({consumible.current_stock} {consumible.unit})"

        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Consumo registrado exitosamente. Stock restante: {consumible.current_stock} {consumible.unit}{alert_message}',
            'new_stock': consumible.current_stock,
            'is_critical': consumible.current_stock <= consumible.min_stock
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al registrar consumo: {str(e)}'})

@app.route('/api/consumibles/<int:consumible_id>/urgent-order', methods=['POST'])
@login_required
def create_urgent_order(consumible_id):
    """Crear orden de compra urgente para un consumible"""
    try:
        consumible = Material.query.filter_by(id=consumible_id, is_consumible=True).first()
        if not consumible:
            return jsonify({'success': False, 'message': 'Consumible no encontrado'})

        # Verificar si ya existe una solicitud pendiente
        existing_request = PurchaseRequest.query.filter_by(
            material_id=consumible_id,
            status='pendiente'
        ).first()

        if existing_request:
            return jsonify({
                'success': False,
                'message': 'Ya existe una solicitud de compra pendiente para este consumible'
            })

        # Calcular cantidad a solicitar (hasta el stock máximo)
        quantity_needed = consumible.max_stock - consumible.current_stock

        # Crear solicitud de compra urgente
        from utils import generate_purchase_request_number
        request_number = generate_purchase_request_number()

        purchase_request = PurchaseRequest(
            request_number=request_number,
            material_id=consumible_id,
            quantity=quantity_needed,
            requested_by=current_user.id,
            status='urgente',  # Estado especial para órdenes urgentes
            notes=f'ORDEN URGENTE - Stock crítico: {consumible.current_stock} {consumible.unit}. Consumible: {consumible.name}'
        )

        db.session.add(purchase_request)
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Orden de compra urgente {request_number} creada',
            'order_number': request_number,
            'quantity': quantity_needed
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al crear orden urgente: {str(e)}'})

@app.route('/api/consumibles/bulk-purchase-order', methods=['POST'])
@login_required
def create_bulk_purchase_order():
    """Crear orden de compra masiva para consumibles críticos"""
    try:
        # Buscar todos los consumibles con stock crítico
        critical_consumibles = Material.query.filter(
            Material.is_consumible == True,
            Material.current_stock <= Material.min_stock
        ).all()

        if not critical_consumibles:
            return jsonify({
                'success': False,
                'message': 'No hay consumibles críticos que requieran pedido'
            })

        # Crear solicitudes de compra para cada consumible crítico
        from utils import generate_purchase_request_number
        orders_created = []
        total_items = 0
        total_cost = 0

        for consumible in critical_consumibles:
            # Verificar que no tenga ya una solicitud pendiente
            existing = PurchaseRequest.query.filter_by(
                material_id=consumible.id,
                status__in=['pendiente', 'urgente']
            ).first()

            if existing:
                continue

            quantity_needed = consumible.max_stock - consumible.current_stock
            item_cost = quantity_needed * (consumible.unit_cost or 0)

            request_number = generate_purchase_request_number()

            purchase_request = PurchaseRequest(
                request_number=request_number,
                material_id=consumible.id,
                quantity=quantity_needed,
                requested_by=current_user.id,
                status='pendiente',
                purchase_cost=item_cost,
                notes=f'Orden masiva - Stock: {consumible.current_stock}/{consumible.max_stock} {consumible.unit}'
            )

            db.session.add(purchase_request)
            orders_created.append({
                'order_number': request_number,
                'consumible': consumible.name,
                'quantity': quantity_needed,
                'cost': item_cost
            })

            total_items += 1
            total_cost += item_cost

        if not orders_created:
            return jsonify({
                'success': False,
                'message': 'Todos los consumibles críticos ya tienen solicitudes pendientes'
            })

        db.session.commit()

        # Generar número de orden maestra
        master_order = f"ORD-MASIVA-{now_mx().strftime('%Y%m%d%H%M%S')}"

        return jsonify({
            'success': True,
            'message': f'Orden de compra masiva creada con {total_items} elementos',
            'master_order': master_order,
            'items_count': total_items,
            'total_cost': total_cost,
            'orders': orders_created,
            'order_url': f'/api/consumibles/purchase-order/{master_order}/pdf'
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al crear orden masiva: {str(e)}'})

@app.route('/api/consumibles/export')
@login_required
def export_consumibles():
    """Exportar lista de consumibles"""
    try:
        consumibles = Material.query.filter_by(is_consumible=True).all()

        # Crear datos para exportar
        export_data = []
        for consumible in consumibles:
            # Calcular estado
            if consumible.current_stock <= consumible.min_stock:
                estado = "Crítico"
            elif consumible.current_stock <= (consumible.min_stock * 1.5):
                estado = "Bajo"
            elif consumible.current_stock >= consumible.max_stock:
                estado = "Completo"
            else:
                estado = "Normal"

            # Calcular próximo pedido estimado
            if consumible.current_stock <= consumible.min_stock:
                proximo_pedido = "Inmediato"
            elif consumible.current_stock <= (consumible.min_stock * 2):
                proximo_pedido = "Esta semana"
            else:
                proximo_pedido = "Próximo mes"

            export_data.append({
                'Código': consumible.code,
                'Nombre': consumible.name,
                'Categoría': consumible.category,
                'Descripción': consumible.description or '',
                'Stock Actual': consumible.current_stock,
                'Stock Mínimo': consumible.min_stock,
                'Stock Máximo': consumible.max_stock,
                'Unidad': consumible.unit,
                'Estado': estado,
                'Próximo Pedido': proximo_pedido,
                'Costo Unitario': consumible.unit_cost or 0,
                'Valor Total Stock': (consumible.current_stock * (consumible.unit_cost or 0)),
                'Último Movimiento': consumible.last_movement.strftime('%d/%m/%Y') if consumible.last_movement else 'Nunca',
                'Cantidad a Pedir': max(0, consumible.max_stock - consumible.current_stock),
                'Costo Reposición': max(0, consumible.max_stock - consumible.current_stock) * (consumible.unit_cost or 0)
            })

        # En una implementación real, aquí generarías un archivo Excel/CSV
        # Por ahora retornamos los datos en JSON
        return jsonify({
            'success': True,
            'data': export_data,
            'filename': f'consumibles_{now_mx().strftime("%Y%m%d_%H%M%S")}.xlsx'
        })

    except Exception as e:
        return jsonify({'success': False, 'message': f'Error al exportar: {str(e)}'})

@app.route('/api/consumibles/statistics')
@login_required
def consumibles_statistics():
    """Obtener estadísticas de consumibles"""
    try:
        consumibles = Material.query.filter_by(is_consumible=True).all()

        total_consumibles = len(consumibles)
        critical_count = 0
        low_count = 0
        normal_count = 0
        complete_count = 0
        total_value = 0
        monthly_consumption_cost = 0

        category_stats = {}
        urgent_orders = []

        for consumible in consumibles:
            # Contar por estado
            if consumible.current_stock <= consumible.min_stock:
                critical_count += 1
                urgent_orders.append({
                    'id': consumible.id,
                    'code': consumible.code,
                    'name': consumible.name,
                    'current_stock': consumible.current_stock,
                    'min_stock': consumible.min_stock,
                    'quantity_needed': consumible.max_stock - consumible.current_stock,
                    'cost_needed': (consumible.max_stock - consumible.current_stock) * (consumible.unit_cost or 0)
                })
            elif consumible.current_stock <= (consumible.min_stock * 1.5):
                low_count += 1
            elif consumible.current_stock >= consumible.max_stock:
                complete_count += 1
            else:
                normal_count += 1

            # Calcular valores
            total_value += consumible.current_stock * (consumible.unit_cost or 0)
            monthly_consumption_cost += (consumible.min_stock or 0) * (consumible.unit_cost or 0)

            # Estadísticas por categoría
            category = consumible.category
            if category not in category_stats:
                category_stats[category] = {
                    'count': 0,
                    'critical': 0,
                    'value': 0
                }

            category_stats[category]['count'] += 1
            category_stats[category]['value'] += consumible.current_stock * (consumible.unit_cost or 0)

            if consumible.current_stock <= consumible.min_stock:
                category_stats[category]['critical'] += 1

        return jsonify({
            'success': True,
            'statistics': {
                'total_consumibles': total_consumibles,
                'critical_count': critical_count,
                'low_count': low_count,
                'normal_count': normal_count,
                'complete_count': complete_count,
                'total_value': round(total_value, 2),
                'monthly_consumption_cost': round(monthly_consumption_cost, 2),
                'category_stats': category_stats,
                'urgent_orders': urgent_orders[:10]  # Primeros 10
            }
        })

    except Exception as e:
        return jsonify({'success': False, 'message': f'Error al obtener estadísticas: {str(e)}'})


def init_consumibles_data():
    """Función para agregar datos de ejemplo de consumibles"""

    # Verificar si ya existen consumibles
    if Material.query.filter_by(is_consumible=True).first():
        return

    # Consumibles de ejemplo
    sample_consumibles = [
        {
            'code': 'CON-ELE-001',
            'name': 'Pilas AA Alcalinas',
            'description': 'Pilas AA para equipos electrónicos',
            'unit': 'piezas',
            'category': 'Electrónicos',
            'current_stock': 25,
            'min_stock': 10,
            'max_stock': 100,
            'unit_cost': 1.50
        },
        {
            'code': 'CON-LIM-001',
            'name': 'Papel Higiénico Industrial',
            'description': 'Rollos de papel higiénico para baños',
            'unit': 'rollos',
            'category': 'Limpieza',
            'current_stock': 5,
            'min_stock': 15,
            'max_stock': 50,
            'unit_cost': 2.25
        },
        {
            'code': 'CON-OFI-001',
            'name': 'Bolígrafos Azules',
            'description': 'Bolígrafos de tinta azul para oficina',
            'unit': 'piezas',
            'category': 'Oficina',
            'current_stock': 8,
            'min_stock': 20,
            'max_stock': 100,
            'unit_cost': 0.75
        },
        {
            'code': 'CON-MAN-001',
            'name': 'Cinta Aislante Negra',
            'description': 'Cinta aislante para mantenimiento eléctrico',
            'unit': 'rollos',
            'category': 'Mantenimiento',
            'current_stock': 3,
            'min_stock': 10,
            'max_stock': 30,
            'unit_cost': 3.50
        },
        {
            'code': 'CON-SEG-001',
            'name': 'Mascarillas N95',
            'description': 'Mascarillas de protección respiratoria',
            'unit': 'piezas',
            'category': 'Seguridad',
            'current_stock': 12,
            'min_stock': 50,
            'max_stock': 200,
            'unit_cost': 2.80
        }
    ]

    for consumible_data in sample_consumibles:
        consumible = Material(
            code=consumible_data['code'],
            name=consumible_data['name'],
            description=consumible_data['description'],
            unit=consumible_data['unit'],
            category=consumible_data['category'],
            current_stock=consumible_data['current_stock'],
            min_stock=consumible_data['min_stock'],
            max_stock=consumible_data['max_stock'],
            unit_cost=consumible_data['unit_cost'],
            is_consumible=True,
            can_recycle=False,
            can_reuse=False
        )

        db.session.add(consumible)

    db.session.commit()
    print("Datos de ejemplo de consumibles agregados")


@app.route('/admin/departments', methods=['GET', 'POST'])
@login_required
@role_required('admin')
def manage_departments():
    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        code = (request.form.get('code') or '').strip() or None
        if not name:
            flash('El nombre es requerido')
        else:
            exists = Department.query.filter(
                db.or_(Department.name==name, Department.code==code if code else False)
            ).first()
            if exists:
                flash('Ya existe un departamento con ese nombre/código')
            else:
                db.session.add(Department(name=name, code=code))
                db.session.commit()
                flash('Departamento creado')
        return redirect(url_for('manage_departments'))

    depts = Department.query.order_by(Department.name).all()
    return render_template('departments.html', depts=depts)

@app.route('/admin/departments/<int:dept_id>/toggle', methods=['POST'])
@login_required
@role_required('admin')
def toggle_department(dept_id):
    d = Department.query.get_or_404(dept_id)
    d.is_active = not d.is_active
    db.session.commit()
    return redirect(url_for('manage_departments'))

# ======== UTILIDADES ROLLOS DE TELA ========

def _roll_status(total, remaining):
    """Devuelve el estado del rollo en función de sus longitudes."""
    try:
        total = float(total or 0)
        remaining = float(remaining or 0)
    except:
        return 'disponible'
    if remaining <= 0:
        return 'agotado'
    if total > 0:
        ratio = remaining / total
    else:
        ratio = 1
    if ratio <= 0.20:
        return 'critico'
    if remaining < total:
        return 'en_uso'
    return 'disponible'


def get_default_width_for_material(material_id):
    """Ancho por defecto para un material de tela:
       - fabric_width del material (si está definido en BD)
       - si no, ancho del último rollo de ese material (si existe)
       - si no, 150 cm por defecto
    """
    material = Material.query.get(material_id)
    if material and material.fabric_width:
        return float(material.fabric_width)
    last_roll = FabricRoll.query.filter_by(material_id=material_id)\
                                .order_by(FabricRoll.id.desc()).first()
    if last_roll and last_roll.width:
        return float(last_roll.width)
    return 150.0


# ======== API: DEFAULTS (ancho, número sugerido) ========

@app.route('/api/fabric-rolls/defaults')
@login_required
def api_fabric_roll_defaults():
    material_id = request.args.get('material_id', type=int)
    if not material_id:
        return jsonify({'success': False, 'message': 'material_id requerido'}), 400

    material = Material.query.get(material_id)
    if not material:
        return jsonify({'success': False, 'message': 'Material no encontrado'}), 404
    if not material.is_fabric_roll:
        return jsonify({'success': False, 'message': 'El material no es de tipo rollo de tela'}), 400

    default_width = get_default_width_for_material(material_id)

    # Sugerencia de número de rollo tipo ROL-YYYYMMDD-### (secuencial del día)
    today_prefix = f"ROL-{now_mx().strftime('%Y%m%d')}-"
    seq = FabricRoll.query.filter(FabricRoll.roll_number.like(f"{today_prefix}%")).count() + 1
    suggested_roll_number = f"{today_prefix}{seq:03d}"

    return jsonify({
        'success': True,
        'default_width': default_width,
        'suggested_roll_number': suggested_roll_number,
        'unit': material.unit
    })


# ======== API: CREAR ROLLO ========

@app.route('/api/fabric-rolls', methods=['POST'])
@login_required
@permission_required('register_movements')
def api_create_fabric_roll():
    try:
        material_id   = request.form.get('material_id', type=int)
        roll_number   = (request.form.get('roll_number') or '').strip()
        total_length  = request.form.get('total_length', type=float)
        notes         = (request.form.get('notes') or '').strip()
        location      = (request.form.get('location') or 'Almacén de Telas').strip()
        provisioned_by_client = (request.form.get('provisioned_by_client') or '').strip() or None

        # Validaciones básicas
        if not material_id or not roll_number or not total_length or total_length <= 0:
            return jsonify({'success': False, 'message': 'Datos inválidos (material, número y longitud son obligatorios)'}), 400

        material = Material.query.get(material_id)
        if not material:
            return jsonify({'success': False, 'message': 'Material no encontrado'}), 404
        if not material.is_fabric_roll:
            return jsonify({'success': False, 'message': 'El material no es de tipo rollo de tela'}), 400

        # roll_number único
        if FabricRoll.query.filter_by(roll_number=roll_number).first():
            return jsonify({'success': False, 'message': 'El número de rollo ya existe'}), 400

        # Ancho forzado por el sistema (ignora lo que venga del form)
        width = get_default_width_for_material(material_id)

        # Crear rollo
        roll = FabricRoll(
            material_id=material_id,
            roll_number=roll_number,
            total_length=total_length,
            remaining_length=total_length,
            width=width,
            status=_roll_status(total_length, total_length),
            location=location,
            provisioned_by_client=provisioned_by_client,
            created_at=now_mx(),
            created_by=current_user.id
        )
        db.session.add(roll)

        # Actualizar stock del material (metros)
        material.current_stock = (material.current_stock or 0) + total_length
        material.last_movement = now_mx()

        # Registrar movimiento de ENTRADA por alta de rollo
        mv = StockMovement(
            material_id=material.id,
            movement_type='entrada',
            quantity=total_length,
            rollos=1,
            reference_type='rollo_alta',
            user_id=current_user.id,
            personal=current_user.username,
            area='Almacén',
            fecha=now_mx().date(),
            hora=now_mx().time(),
            notes=f'Alta de rollo {roll_number} (ancho {width} cm)'
        )
        db.session.add(mv)

        db.session.commit()
        return jsonify({'success': True, 'message': 'Rollo creado', 'roll_id': roll.id})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al crear rollo: {str(e)}'}), 500


# ======== API: CORTE DE ROLLO ========

# Etiqueta visible de cada motivo de corte.
CUT_REASON_LABELS = {
    'produccion':  'Producción',
    'muestra':     'Muestra',
    'desperdicio': 'Desperdicio',
    'defecto':     'Material Defectuoso',
    'ajuste':      'Ajuste de Inventario',
}

# Todo corte sale de la tela de algún proyecto, incluida la merma: sin FP el
# metraje queda fuera de todo costeo, así que se rechaza el corte. El único
# motivo exento es el ajuste de inventario, que no es una salida de material.
CUT_REASONS_REQUIRING_FP = {'produccion', 'muestra', 'defecto', 'desperdicio'}

# Área a registrar cuando el corte no lleva un área real de destino. Antes todos
# caían en 'Producción', lo que hacía parecer que una merma o un ajuste había
# salido a producción.
CUT_REASON_DEFAULT_AREA = {
    'produccion':  'Producción',
    'muestra':     'Muestra',
    'desperdicio': 'Desperdicio',
    'defecto':     'Material Defectuoso',
    'ajuste':      'Ajuste de Inventario',
}


@app.route('/api/fabric-rolls/cut', methods=['POST'])
@login_required
@permission_required('register_movements')
def api_cut_fabric_roll():
    try:
        roll_id     = request.form.get('roll_id', type=int)
        cut_length  = request.form.get('cut_length', type=float)
        reason      = (request.form.get('reason') or '').strip()
        fp_code     = (request.form.get('fp_code') or '').strip()
        area        = (request.form.get('area') or '').strip()
        notes       = (request.form.get('notes') or '').strip()

        if not roll_id or not cut_length or cut_length <= 0:
            return jsonify({'success': False, 'message': 'Datos inválidos'}), 400

        if not reason:
            return jsonify({'success': False, 'message': 'Debe seleccionar un motivo de corte'}), 400

        # La tela que sale hacia un proyecto siempre lleva FP: sin ella el metraje
        # queda sin proyecto al que cargarse y no descuenta lo abastecido.
        if reason in CUT_REASONS_REQUIRING_FP and not fp_code:
            return jsonify({
                'success': False,
                'message': f'Debe indicar la FP para un corte de {CUT_REASON_LABELS.get(reason, reason)}'
            }), 400

        # Un ajuste de inventario no sale a ningún proyecto.
        if reason == 'ajuste':
            fp_code = ''

        # Ajuste de inventario solo para admins
        if reason == 'ajuste' and current_user.role != 'admin':
            return jsonify({'success': False, 'message': 'Solo los administradores pueden hacer ajustes de inventario'}), 403

        roll = FabricRoll.query.get(roll_id)
        if not roll:
            return jsonify({'success': False, 'message': 'Rollo no encontrado'}), 404

        # Calcular límite según motivo
        max_allowed = roll.remaining_length or 0

        if reason == 'produccion' and fp_code:
            # Para producción: límite = min(abastecido pendiente de entrega, longitud restante)
            # PERO si free_exit_enabled, no hay límite de abastecido pendiente
            if not get_free_exit_enabled():
                material_check = roll.material
                supplied_items = RequestItem.query.join(Request).filter(
                    Request.project.has(Project.fp_code == fp_code),
                    RequestItem.material_id == material_check.id,
                    RequestItem.item_status == 'abastecido'   # solo abastecidos
                ).all()
                total_supplied_pending = sum(
                    round(max((float(item.quantity_supplied or 0)) - (float(item.quantity_delivered or 0)), 0), 2)
                    for item in supplied_items
                )
                if total_supplied_pending > 0:
                    max_allowed = min(total_supplied_pending, roll.remaining_length or 0)

        if cut_length > max_allowed + 0.001:  # tolerancia de redondeo
            return jsonify({'success': False, 'message': f'La longitud de corte excede el máximo permitido ({max_allowed:.2f} m)'}), 400

        # === CAPTURAR VALOR ANTES DEL CORTE ===
        old_remaining = roll.remaining_length

        # Actualizar longitudes / estado
        roll.remaining_length = (roll.remaining_length or 0) - cut_length
        roll.status = _roll_status(roll.total_length, roll.remaining_length)

        # Marcar fecha de término cuando el rollo se agota
        if (roll.remaining_length or 0) <= 0.001 and not roll.finished_at:
            roll.finished_at = now_mx()
        elif (roll.remaining_length or 0) > 0.001:
            # Si por un ajuste vuelve a tener longitud, limpiar la fecha de término
            roll.finished_at = None

        # Actualizar stock del material
        material = roll.material
        previous_stock = round(material.current_stock or 0, 4)
        material.current_stock = (material.current_stock or 0) - cut_length
        material.last_movement = now_mx()

        # === ACTUALIZAR quantity_delivered EN LOS RequestItems (solo Producción) ===
        if reason == 'produccion' and fp_code:
            to_deliver = cut_length
            abastecidos = RequestItem.query.join(Request).filter(
                Request.project.has(Project.fp_code == fp_code),
                RequestItem.material_id == material.id,
                RequestItem.item_status == 'abastecido'
            ).order_by(RequestItem.id.asc()).all()   # FIFO

            for req_item in abastecidos:
                if to_deliver <= 0:
                    break
                disponible = round(max((float(req_item.quantity_supplied or 0)) - (float(req_item.quantity_delivered or 0)), 0), 2)
                if disponible <= 0:
                    continue
                applying = min(disponible, to_deliver)
                req_item.quantity_delivered = (req_item.quantity_delivered or 0) + applying
                to_deliver -= applying

                # Si ya se entregó todo lo abastecido de este ítem → entregado
                if abs((req_item.quantity_delivered or 0) - (req_item.quantity_supplied or 0)) < 0.001:
                    req_item.item_status = 'entregado'

                # Recalcular status de la requisición padre
                req = req_item.request
                statuses = [i.item_status for i in req.items]
                if all(s == 'entregado' for s in statuses):
                    req.status = 'entregado'
                elif any(s in ('abastecido', 'entregado') for s in statuses):
                    req.status = 'en_progreso'

        # Movimiento de inventario por el corte (salida, o ajuste si ese es el motivo)
        mot = f'Corte rollo {roll.roll_number}'
        if reason:
            mot += f' · Motivo: {CUT_REASON_LABELS.get(reason, reason)}'
        if fp_code:
            mot += f' · FP: {fp_code}'
        if area:
            mot += f' · Área: {area}'
        if notes:
            mot += f' · {notes}'

        # Un ajuste de inventario NO es una salida de material: se registra como
        # 'ajuste' (cantidad negativa + stock previo, igual que el ajuste manual)
        # para que no infle las salidas ni los reportes por proyecto.
        is_adjustment = (reason == 'ajuste')

        mv = StockMovement(
            material_id=material.id,
            movement_type='ajuste' if is_adjustment else 'salida',
            quantity=-cut_length if is_adjustment else cut_length,
            previous_stock=previous_stock if is_adjustment else None,
            rollos=0,
            fp_code=fp_code if fp_code else None,
            unit_cost=material.unit_cost,
            reference_type='corte_rollo',
            reference_id=roll.id,       # Vínculo directo al rollo para actualizaciones futuras
            fabric_roll_id=roll.id,     # FK explícita al rollo de origen (para mostrar/filtrar)
            user_id=current_user.id,
            personal=current_user.username,
            # Sin área explícita se usa la del motivo; antes todo caía en
            # 'Producción' y una merma parecía material entregado a producción.
            area=area if area else CUT_REASON_DEFAULT_AREA.get(reason, 'Almacén'),
            fecha=now_mx().date(),
            hora=now_mx().time(),
            notes=mot
        )
        db.session.add(mv)

        # === AUDIT LOG ===
        log_change('fabric_roll', roll.id, 'UPDATE', {
            'remaining_length': (old_remaining, roll.remaining_length),
            'status':           (None, roll.status),
        }, notes=f'Corte {cut_length}m — Rollo {roll.roll_number} · {mot}')

        db.session.commit()
        return jsonify({'success': True, 'message': 'Corte registrado', 'remaining': roll.remaining_length, 'status': roll.status})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al cortar: {str(e)}'}), 500


# ======== API: ACTUALIZAR ROLLO ========

@app.route('/api/fabric-rolls/update', methods=['POST','PUT'])
@login_required
@permission_required('register_movements')
def api_update_fabric_roll():
    try:
        roll_id      = request.form.get('roll_id', type=int)
        if not roll_id:
            return jsonify({'success': False, 'message': 'roll_id requerido'}), 400

        roll = FabricRoll.query.get(roll_id)
        if not roll:
            return jsonify({'success': False, 'message': 'Rollo no encontrado'}), 404

        # Solo se puede editar roll_number y location
        new_number = (request.form.get('roll_number') or '').strip()
        if new_number and new_number != roll.roll_number:
            if FabricRoll.query.filter(FabricRoll.roll_number == new_number, FabricRoll.id != roll.id).first():
                return jsonify({'success': False, 'message': 'El número de rollo ya existe'}), 400

            old_number = roll.roll_number
            roll.roll_number = new_number

            # ── Actualizar notas de StockMovements vinculados a este rollo ──
            # 1. Cortes con vínculo directo (reference_id = roll.id)
            direct_cuts = StockMovement.query.filter(
                StockMovement.reference_type == 'corte_rollo',
                StockMovement.reference_id == roll.id
            ).all()
            for mv in direct_cuts:
                if mv.notes:
                    mv.notes = mv.notes.replace(old_number, new_number)

            # 2. Cortes históricos sin reference_id (compatibilidad hacia atrás)
            #    Filtramos por material + reference_type para evitar falsos positivos
            legacy_cuts = StockMovement.query.filter(
                StockMovement.reference_type == 'corte_rollo',
                StockMovement.material_id == roll.material_id,
                StockMovement.reference_id == None,
                StockMovement.notes.contains(old_number)
            ).all()
            for mv in legacy_cuts:
                if mv.notes:
                    mv.notes = mv.notes.replace(old_number, new_number)

        new_location = (request.form.get('location') or '').strip()
        if new_location:
            roll.location = new_location

        db.session.commit()
        return jsonify({'success': True, 'message': 'Rollo actualizado'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al actualizar rollo: {str(e)}'}), 500


# ======== API: ELIMINAR ROLLO ========

@app.route('/api/fabric-rolls/<int:roll_id>', methods=['DELETE'])
@login_required
@role_required('admin')
def api_delete_fabric_roll(roll_id):
    try:
        roll = FabricRoll.query.get(roll_id)
        if not roll:
            return jsonify({'success': False, 'message': 'Rollo no encontrado'}), 404

        # Ajustar stock del material (sale lo que quedaba)
        material = roll.material
        if roll.remaining_length and roll.remaining_length > 0:
            material.current_stock = (material.current_stock or 0) - roll.remaining_length
            material.last_movement = now_mx()
            # Registrar como AJUSTE de inventario (cantidad negativa = salida)
            mv = StockMovement(
                material_id=material.id,
                movement_type='ajuste',
                quantity=-roll.remaining_length,   # Negativo = salida de inventario
                rollos=0,
                reference_type='ajuste_eliminacion_rollo',
                user_id=current_user.id,
                personal=current_user.username,
                area='Almacén',
                fecha=now_mx().date(),
                hora=now_mx().time(),
                notes=f'Eliminación de rollo {roll.roll_number} — ajuste de inventario por {roll.remaining_length} m'
            )
            db.session.add(mv)


        db.session.delete(roll)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Rollo eliminado'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al eliminar rollo: {str(e)}'}), 500



# ======== API: INFORMACIÓN DE PRODUCCIÓN ========

@app.route('/api/fabric-rolls/production-info')
@login_required
def api_fabric_roll_production_info():
    fp_code    = request.args.get('fp_code')
    material_id = request.args.get('material_id', type=int)

    if not fp_code or not material_id:
        return jsonify({'success': False, 'message': 'Se requiere fp_code y material_id'}), 400

    # Buscar el proyecto
    project = Project.query.filter_by(fp_code=fp_code).first()
    if not project:
        if get_free_exit_enabled():
            return jsonify({
                'success': True,
                'project_name': 'Proyecto Nuevo/No Registrado',
                'client': 'N/D',
                'has_requisition': False,
                'total_pending': 0,
                'areas': []
            })
        return jsonify({'success': False, 'message': 'Proyecto no encontrado'}), 404

    # ¿Existe ALGUNA requisición de este material para este proyecto?
    any_req = RequestItem.query.join(Request).filter(
        Request.project_id == project.id,
        RequestItem.material_id == material_id
    ).first()

    if not any_req:
        # No hay ninguna requisición de este material en este FP
        return jsonify({
            'success': True,
            'project_name': project.name,
            'client': project.client,
            'has_requisition': False,   # ← clave para el frontend
            'total_pending': 0,
            'areas': []
        })

    # Buscar ítems listos para entrega — SOLO los que ya fueron ABASTECIDOS.
    # 'pendiente' y 'pendiente_compra' no tienen material confirmado en almacén.
    pending_items = RequestItem.query.join(Request).filter(
        Request.project_id == project.id,
        RequestItem.material_id == material_id,
        RequestItem.item_status == 'abastecido'   # ← solo abastecido
    ).all()

    areas_with_pending = {}
    total_pending = 0

    for item in pending_items:
        # Cantidad lista para entrega = abastecido - ya entregado
        qty = round(max((float(item.quantity_supplied or 0)) - (float(item.quantity_delivered or 0)), 0), 2)
        if qty > 0:
            area = item.request.area or item.request.department or 'Sin Área'
            areas_with_pending[area] = areas_with_pending.get(area, 0) + qty
            total_pending += qty

    # Si no hay ningún ítem abastecido con cantidad pendiente, indicarlo
    if total_pending == 0:
        return jsonify({
            'success': True,
            'project_name': project.name,
            'client': project.client,
            'has_requisition': True,
            'abastecido': False,   # hay requisición pero no está abastecida
            'total_pending': 0,
            'areas': []
        })

    areas_list = [{'area': area, 'pending': round(pending, 4)}
                  for area, pending in areas_with_pending.items()]

    return jsonify({
        'success': True,
        'project_name': project.name,
        'client': project.client,
        'has_requisition': True,
        'abastecido': True,
        'total_pending': round(total_pending, 4),
        'areas': areas_list
    })

# ===== ADMINISTRACIÓN: Toggle validación de stock =====
@app.route('/admin/toggle-stock-check', methods=['POST'])
@login_required
@role_required('admin')
def admin_toggle_stock_check():
    """Habilita o deshabilita la validación de stock suficiente antes de salidas.
    Cualquier admin puede usar este endpoint. El estado se persiste en system_config.
    """
    try:
        cfg = SystemConfig.query.filter_by(key='stock_check_enabled').first()
        if not cfg:
            cfg = SystemConfig(key='stock_check_enabled', value='0')
            db.session.add(cfg)

        # Alternar valor
        new_value = '0' if cfg.value == '1' else '1'
        cfg.value = new_value
        cfg.updated_by = current_user.id
        cfg.updated_at = now_mx()
        db.session.commit()

        enabled = new_value == '1'
        return jsonify({
            'success': True,
            'enabled': enabled,
            'message': 'Validación de stock ACTIVADA ✅' if enabled else 'Validación de stock DESACTIVADA — se permiten salidas con stock negativo ⚠️'
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error al cambiar configuración: {str(e)}'}), 500

# ===== ADMINISTRACIÓN: Toggle salidas libres sin requisición =====
@app.route('/admin/toggle-free-exit', methods=['POST'])
@login_required
@role_required('admin')
def admin_toggle_free_exit():
    """Habilita o deshabilita las salidas libres (sin FP ni requisición previa).
    Útil durante el período de transición mientras el equipo se familiariza con el sistema.
    """
    try:
        cfg = SystemConfig.query.filter_by(key='free_exit_enabled').first()
        if not cfg:
            cfg = SystemConfig(key='free_exit_enabled', value='0')
            db.session.add(cfg)

        new_value = '0' if cfg.value == '1' else '1'
        cfg.value = new_value
        cfg.updated_by = current_user.id
        cfg.updated_at = now_mx()
        db.session.commit()

        enabled = new_value == '1'
        return jsonify({
            'success': True,
            'enabled': enabled,
            'message': 'Salidas Libres ACTIVADAS ✅ — se pueden registrar salidas sin requisición' if enabled
                       else 'Salidas Libres DESACTIVADAS — se requiere requisición para toda salida'
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'}), 500



from sqlalchemy import asc

@app.route('/admin/users-and-codes', methods=['GET'])
@login_required
@role_required('admin')
def admin_users_and_codes():
    # Lista de usuarios
    users = User.query.order_by(User.id.desc()).all()

    # Lista de códigos (fijos y cualesquiera extra que existan)
    codes = VerificationCode.query.order_by(asc(VerificationCode.role), asc(VerificationCode.code)).all()

    # Derivado de VALID_CODES, que es lo que valida el registro: así la página
    # no puede mostrar un código que el alta rechace, como pasó con el de
    # Jefe de Área.
    fixed_codes = sorted(VALID_CODES.items(), key=lambda par: par[1])

    return render_template('admin_users_codes.html',
                           users=users,
                           codes=codes,
                           areas=available_areas(),
                           fixed_codes=fixed_codes)


# ===== ADMINISTRACIÓN DE CATEGORÍAS =====
@app.route('/admin/categories')
@login_required
@role_required('admin')
def admin_categories():
    """Página de administración de categorías"""
    categories = Category.query.order_by(Category.name).all()
    return render_template('admin_categories.html', categories=categories)


@app.route('/admin/categories/add', methods=['POST'])
@login_required
@role_required('admin')
def admin_add_category():
    """Agregar nueva categoría"""
    try:
        name = request.form.get('name', '').strip()
        description = request.form.get('description', '').strip()
        is_fabric = bool(request.form.get('is_fabric'))

        if not name:
            flash('El nombre es requerido', 'error')
            return redirect(url_for('admin_categories'))

        # Verificar duplicado
        existing = Category.query.filter_by(name=name).first()
        if existing:
            flash('Ya existe una categoría con ese nombre', 'error')
            return redirect(url_for('admin_categories'))

        category = Category(
            name=name,
            description=description if description else None,
            is_fabric=is_fabric,
            is_active=True,
            synced_at=now_mx()
        )

        db.session.add(category)
        db.session.commit()
        flash(f'Categoría "{name}" creada exitosamente', 'success')

    except Exception as e:
        db.session.rollback()
        flash(f'Error al crear categoría: {str(e)}', 'error')

    return redirect(url_for('admin_categories'))


@app.route('/admin/categories/<int:category_id>/edit', methods=['POST'])
@login_required
@role_required('admin')
def admin_edit_category(category_id):
    """Editar categoría existente"""
    try:
        category = Category.query.get_or_404(category_id)

        name = request.form.get('name', '').strip()
        description = request.form.get('description', '').strip()
        is_fabric = bool(request.form.get('is_fabric'))
        is_active = bool(request.form.get('is_active'))

        if not name:
            flash('El nombre es requerido', 'error')
            return redirect(url_for('admin_categories'))

        # Verificar duplicado (exceptuando la categoría actual)
        existing = Category.query.filter(
            Category.name == name,
            Category.id != category_id
        ).first()
        if existing:
            flash('Ya existe otra categoría con ese nombre', 'error')
            return redirect(url_for('admin_categories'))

        category.name = name
        category.description = description if description else None
        category.is_fabric = is_fabric
        category.is_active = is_active
        category.synced_at = now_mx()

        db.session.commit()
        flash(f'Categoría "{name}" actualizada', 'success')

    except Exception as e:
        db.session.rollback()
        flash(f'Error al actualizar: {str(e)}', 'error')

    return redirect(url_for('admin_categories'))


@app.route('/admin/categories/<int:category_id>/toggle', methods=['POST'])
@login_required
@role_required('admin')
def admin_toggle_category(category_id):
    """Activar/Desactivar categoría"""
    try:
        category = Category.query.get_or_404(category_id)
        category.is_active = not category.is_active
        db.session.commit()

        status = "activada" if category.is_active else "desactivada"
        return jsonify({'success': True, 'message': f'Categoría {status}'})

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/admin/categories/<int:category_id>/delete', methods=['POST'])
@login_required
@role_required('admin')
def admin_delete_category(category_id):
    """Eliminar categoría (solo si no está sincronizada)"""
    try:
        category = Category.query.get_or_404(category_id)

        # No permitir eliminar categorías sincronizadas
        if category.remote_id:
            return jsonify({
                'success': False,
                'message': 'No se pueden eliminar categorías sincronizadas'
            })

        # Verificar si hay materiales usando esta categoría
        materials_count = Material.query.filter_by(category_id=category_id).count()
        if materials_count > 0:
            return jsonify({
                'success': False,
                'message': f'Esta categoría tiene {materials_count} materiales asociados'
            })

        name = category.name
        db.session.delete(category)
        db.session.commit()

        return jsonify({'success': True, 'message': f'Categoría "{name}" eliminada'})

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/admin/codes/reseed', methods=['POST'])
@login_required
@role_required('admin')
def admin_codes_reseed():
    try:
        seed_verification_codes_fixed()  # <- la que te compartí antes (códigos permanentes)
        return jsonify({'success': True, 'message': 'Códigos fijos verificados/insertados.'})
    except Exception as e:
        return jsonify({'success': False, 'message': f'Error: {str(e)}'}), 500


@app.route('/admin/users/<int:user_id>/set-role', methods=['POST'])
@login_required
@role_required('admin')
def admin_user_set_role(user_id):
    try:
        role = (request.form.get('role') or '').strip()
        if role not in ('requisitador', 'almacenista', 'admin', 'jefe_area'):
            return jsonify({'success': False, 'message': 'Rol inválido'}), 400

        u = User.query.get_or_404(user_id)
        u.role = role
        # Un Jefe de Área sin área asignada no vería nada, así que se avisa.
        aviso = ''
        if role == 'jefe_area' and not (u.area or '').strip():
            aviso = ' Falta asignarle su área para que pueda ver información.'
        elif role != 'jefe_area':
            u.area = None   # el área solo aplica a ese rol
        db.session.commit()
        return jsonify({'success': True, 'message': f'Rol actualizado a {u.role_label}.{aviso}',
                        'needs_area': role == 'jefe_area' and not (u.area or '').strip()})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'}), 500


@app.route('/admin/users/<int:user_id>/set-area', methods=['POST'])
@login_required
@role_required('admin')
def admin_user_set_area(user_id):
    """Asigna el área de un Jefe de Área: define todo lo que puede ver."""
    try:
        u = User.query.get_or_404(user_id)
        if u.role != 'jefe_area':
            return jsonify({'success': False,
                            'message': 'El área solo aplica a un Jefe de Área'}), 400

        area = (request.form.get('area') or '').strip()
        anterior = u.area or '—'
        u.area = area or None
        db.session.commit()
        log_change('user', u.id, 'UPDATE', {'area': (anterior, u.area or '—')},
                   notes=f'Área del Jefe de Área {u.username}')
        return jsonify({'success': True, 'area': u.area or '',
                        'message': f'Área asignada: {u.area or "sin asignar"}'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'}), 500


@app.route('/admin/users/<int:user_id>/toggle-leader', methods=['POST'])
@login_required
@role_required('admin')
def admin_user_toggle_leader(user_id):
    try:
        u = User.query.get_or_404(user_id)
        u.is_leader = not bool(u.is_leader)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Estado de líder actualizado', 'is_leader': u.is_leader})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'}), 500


@app.route('/admin/users/<int:user_id>/reset-password', methods=['POST'])
@login_required
@role_required('admin')
def admin_user_reset_password(user_id):
    try:
        u = User.query.get_or_404(user_id)
        # contraseña temporal simple (ajústala si quieres más compleja)
        import secrets, string
        alphabet = string.ascii_letters + string.digits
        temp_pw = ''.join(secrets.choice(alphabet) for _ in range(10))
        u.password_hash = generate_password_hash(temp_pw)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Contraseña temporal generada', 'temp_password': temp_pw})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': f'Error: {str(e)}'}), 500

# ======== API: EXPORTAR ROLLOS ========

@app.route('/api/fabric-rolls/export')
@login_required
def api_export_fabric_rolls():
    # Requisitadores no pueden exportar el inventario de rollos
    if current_user.role == 'requisitador':
        flash('No tiene permisos para exportar el inventario de rollos de tela.', 'warning')
        return redirect(url_for('fabric_rolls'))
    try:
        rolls = FabricRoll.query.join(Material).all()
        data = []
        for r in rolls:
            unit_cost = r.material.unit_cost or 0
            data.append({
                'Rollo': r.roll_number,
                'Material': r.material.code,
                'Nombre': r.material.name,
                'Total (m)': r.total_length,
                'Disponible (m)': r.remaining_length,
                'Ancho (cm)': r.width,
                'Estado': r.status,
                'Valor ($)': (r.remaining_length or 0) * unit_cost,
                'Notas': r.notes or ''
            })
        df = pd.DataFrame(data)
        timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
        filename = f'rollos_tela_{timestamp}.xlsx'
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        df.to_excel(filepath, index=False, sheet_name='Rollos')
        return send_file(filepath, as_attachment=True, download_name=filename)
    except Exception as e:
        return jsonify({'success': False, 'message': f'Error al exportar: {str(e)}'}), 500


# ======== HISTORIAL: REDIRECCIÓN PRÁCTICA ========

@app.route('/fabric-rolls/<int:roll_id>/history')
@login_required
def roll_history(roll_id):
    """Historial completo de un rollo de tela:
    - cuándo se registró y quién lo registró
    - cuándo se terminó (agotó)
    - todos los movimientos de corte/salida que provienen de él
    """
    roll = FabricRoll.query.get_or_404(roll_id)

    # Movimientos vinculados al rollo. Se incluye el vínculo por FK (fabric_roll_id)
    # y, por compatibilidad con cortes antiguos, el vínculo débil reference_id.
    movements = StockMovement.query.filter(
        db.or_(
            StockMovement.fabric_roll_id == roll.id,
            db.and_(
                StockMovement.reference_type == 'corte_rollo',
                StockMovement.reference_id == roll.id
            )
        )
    ).order_by(StockMovement.created_at.asc()).all()

    # Total cortado/salido del rollo. Los ajustes de corte se guardan con
    # cantidad negativa, pero también son metros que salieron del rollo.
    total_cut = sum(
        abs(m.quantity or 0) for m in movements
        if m.movement_type == 'salida' or (m.movement_type == 'ajuste' and (m.quantity or 0) < 0)
    )

    # Datos de proyecto para mostrar nombre/cliente junto al FP
    fp_codes = {m.fp_code for m in movements if m.fp_code}
    projects_dict = {}
    if fp_codes:
        for p in Project.query.filter(Project.fp_code.in_(fp_codes)).all():
            projects_dict[p.fp_code] = {'nombre': p.name or '', 'cliente': p.client or ''}

    creator = User.query.get(roll.created_by) if roll.created_by else None

    return render_template('fabric_roll_history.html',
                           roll=roll,
                           movements=movements,
                           total_cut=total_cut,
                           projects_dict=projects_dict,
                           creator=creator)


# ======== UBICACIONES / ÁREAS DE ALMACÉN ========

def seed_warehouse_locations():
    """Poblar la tabla warehouse_location con los valores por defecto si está vacía."""
    almacenes_default = [
        'Almacén Principal',
        'Almacén de Telas',
        'Almacén de Tubo',
        'Área de Producción',
        'Área de Impresión',
        'Área de Costura',
        'Compras',
    ]
    areas_default = [
        'Costura',
        'Impresion',
        'Metal',
        'Staging',
        'Montaje',
        'Administrativo',
    ]

    changed = False
    for i, name in enumerate(almacenes_default):
        exists = WarehouseLocation.query.filter_by(name=name, location_type='almacen').first()
        if not exists:
            db.session.add(WarehouseLocation(name=name, location_type='almacen', sort_order=i))
            changed = True

    for i, name in enumerate(areas_default):
        exists = WarehouseLocation.query.filter_by(name=name, location_type='area').first()
        if not exists:
            db.session.add(WarehouseLocation(name=name, location_type='area', sort_order=i))
            changed = True

    if changed:
        try:
            db.session.commit()
            app.logger.info('✅ Ubicaciones de almacén sembradas correctamente.')
        except Exception as e:
            db.session.rollback()
            app.logger.error(f'Error sembrando ubicaciones: {e}')


# ── API pública: lista de ubicaciones para los dropdowns ──────────────────────

@app.route('/api/warehouse-locations')
@login_required
def api_warehouse_locations():
    """Devuelve las ubicaciones activas por tipo para poblar dropdowns dinámicamente."""
    loc_type = request.args.get('type', 'almacen')  # 'almacen' | 'area'
    try:
        locations = (
            WarehouseLocation.query
            .filter_by(location_type=loc_type, is_active=True)
            .order_by(WarehouseLocation.sort_order, WarehouseLocation.name)
            .all()
        )
        return jsonify({
            'success': True,
            'locations': [{'id': l.id, 'name': l.name} for l in locations]
        })
    except Exception as e:
        app.logger.error(f'Error obteniendo warehouse_locations (type={loc_type}): {e}')
        return jsonify({'success': False, 'locations': [], 'message': str(e)}), 500


# ── Pantalla de administración ────────────────────────────────────────────────

@app.route('/admin/locations')
@login_required
@role_required('admin')
def admin_locations():
    """Página de administración de ubicaciones de almacén."""
    almacenes = (WarehouseLocation.query
                 .filter_by(location_type='almacen')
                 .order_by(WarehouseLocation.sort_order, WarehouseLocation.name)
                 .all())
    areas = (WarehouseLocation.query
             .filter_by(location_type='area')
             .order_by(WarehouseLocation.sort_order, WarehouseLocation.name)
             .all())
    return render_template('admin_locations.html', almacenes=almacenes, areas=areas)


@app.route('/admin/locations/add', methods=['POST'])
@login_required
@role_required('admin')
def admin_add_location():
    """Agregar nueva ubicación."""
    try:
        name          = request.form.get('name', '').strip()
        location_type = request.form.get('location_type', 'almacen').strip()
        sort_order    = int(request.form.get('sort_order', 0) or 0)

        if not name:
            flash('El nombre es requerido.', 'error')
            return redirect(url_for('admin_locations'))

        if location_type not in ('almacen', 'area'):
            flash('Tipo de ubicación inválido.', 'error')
            return redirect(url_for('admin_locations'))

        existing = WarehouseLocation.query.filter_by(name=name, location_type=location_type).first()
        if existing:
            flash(f'Ya existe una entrada con ese nombre en este tipo.', 'error')
            return redirect(url_for('admin_locations'))

        loc = WarehouseLocation(name=name, location_type=location_type, sort_order=sort_order)
        db.session.add(loc)
        db.session.commit()
        flash(f'"{name}" agregado correctamente.', 'success')

    except Exception as e:
        db.session.rollback()
        flash(f'Error al agregar: {str(e)}', 'error')

    return redirect(url_for('admin_locations'))


@app.route('/admin/locations/<int:loc_id>/edit', methods=['POST'])
@login_required
@role_required('admin')
def admin_edit_location(loc_id):
    """Editar nombre y orden de una ubicación."""
    try:
        loc = WarehouseLocation.query.get_or_404(loc_id)
        name       = request.form.get('name', '').strip()
        sort_order = int(request.form.get('sort_order', 0) or 0)

        if not name:
            return jsonify({'success': False, 'message': 'El nombre es requerido.'})

        # Verificar duplicado
        dup = WarehouseLocation.query.filter(
            WarehouseLocation.name == name,
            WarehouseLocation.location_type == loc.location_type,
            WarehouseLocation.id != loc_id
        ).first()
        if dup:
            return jsonify({'success': False, 'message': 'Ya existe una entrada con ese nombre.'})

        loc.name       = name
        loc.sort_order = sort_order
        db.session.commit()
        return jsonify({'success': True, 'message': f'"{name}" actualizado.'})

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/admin/locations/<int:loc_id>/toggle', methods=['POST'])
@login_required
@role_required('admin')
def admin_toggle_location(loc_id):
    """Activar / Desactivar una ubicación."""
    try:
        loc = WarehouseLocation.query.get_or_404(loc_id)
        loc.is_active = not loc.is_active
        db.session.commit()
        status = 'activado' if loc.is_active else 'desactivado'
        return jsonify({'success': True, 'message': f'"{loc.name}" {status}.', 'is_active': loc.is_active})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})


@app.route('/admin/locations/<int:loc_id>/delete', methods=['POST'])
@login_required
@role_required('admin')
def admin_delete_location(loc_id):
    """Eliminar permanentemente una ubicación (solo si no tiene movimientos asociados)."""
    try:
        loc = WarehouseLocation.query.get_or_404(loc_id)
        name = loc.name
        db.session.delete(loc)
        db.session.commit()
        return jsonify({'success': True, 'message': f'"{name}" eliminado.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'message': str(e)})



# ==============================================================================
# ===== INVENTARIO DE HERRAMIENTAS =============================================
# ==============================================================================
# Secciones:
#   1. Helpers (código, foto, estado, disponibilidad, traslapes)
#   2. Páginas (listado, ficha, agenda de apartados, foto)
#   3. API de herramientas (alta, edición, baja)
#   4. API de préstamos (salida / devolución)
#   5. API de reparaciones
#   6. API de apartados (con validación de traslape)
# ==============================================================================

TOOL_STATUSES    = ('disponible', 'prestada', 'en_reparacion', 'baja')
TOOL_CONDITIONS  = ('nuevo', 'bueno', 'regular', 'malo')


# ── 1. Helpers ────────────────────────────────────────────────────────────────

def _next_tool_code():
    """Genera el siguiente código consecutivo HERR-0001."""
    last = (Tool.query
            .filter(Tool.code.like('HERR-%'))
            .order_by(Tool.id.desc())
            .first())
    n = 1
    if last and last.code:
        try:
            n = int(last.code.split('-')[-1]) + 1
        except (ValueError, IndexError):
            n = (Tool.query.count() or 0) + 1
    # Evitar colisiones si alguien insertó códigos a mano
    while Tool.query.filter_by(code=f'HERR-{n:04d}').first():
        n += 1
    return f'HERR-{n:04d}'


def _allowed_image(filename):
    return ('.' in filename and
            filename.rsplit('.', 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS)


def _save_tool_photo(file_storage, tool_code):
    """Guarda la foto en uploads/herramientas y devuelve el nombre del archivo.
    Devuelve None si no se envió archivo; lanza ValueError si el formato no sirve."""
    if not file_storage or not file_storage.filename:
        return None
    if not _allowed_image(file_storage.filename):
        raise ValueError('Formato de imagen no permitido. Usa PNG, JPG, GIF o WEBP.')

    ext = file_storage.filename.rsplit('.', 1)[1].lower()
    stamp = now_mx().strftime('%Y%m%d%H%M%S')
    filename = secure_filename(f'{tool_code}_{stamp}.{ext}')
    file_storage.save(os.path.join(TOOL_PHOTOS_FOLDER, filename))
    return filename


def _delete_tool_photo(filename):
    if not filename:
        return
    try:
        path = os.path.join(TOOL_PHOTOS_FOLDER, filename)
        if os.path.exists(path):
            os.remove(path)
    except Exception as e:
        app.logger.warning(f'No se pudo borrar la foto {filename}: {e}')


def _parse_date(value):
    """'2026-08-27' → date. Devuelve None si viene vacío o mal formado."""
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def _parse_float(value, default=0.0):
    try:
        if value is None or str(value).strip() == '':
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _refresh_tool_status(tool):
    """Recalcula el estado operativo a partir de préstamos y reparaciones abiertos.
    No toca las herramientas dadas de baja."""
    if tool.status == 'baja':
        return tool.status

    open_repair = (ToolRepair.query
                   .filter_by(tool_id=tool.id, status='en_proceso')
                   .first())
    if open_repair:
        tool.status = 'en_reparacion'
        return tool.status

    open_loan = (ToolLoan.query
                 .filter_by(tool_id=tool.id, actual_return_date=None)
                 .first())
    tool.status = 'prestada' if open_loan else 'disponible'
    return tool.status


def _tool_busy_ranges(tool_id, exclude_reservation_id=None):
    """Rangos de fechas en los que la herramienta está comprometida:
    apartados vigentes + préstamos abiertos con fecha esperada de retorno."""
    ranges = []

    q = ToolReservation.query.filter(
        ToolReservation.tool_id == tool_id,
        ToolReservation.status.in_(['pendiente', 'en_uso'])
    )
    if exclude_reservation_id:
        q = q.filter(ToolReservation.id != exclude_reservation_id)

    listed_reservations = set()
    for r in q.all():
        listed_reservations.add(r.id)
        ranges.append({
            'kind': 'apartado',
            'start': r.start_date,
            'end': r.end_date,
            'label': f'Apartada por {r.area}',
            'reservation_id': r.id
        })

    for l in ToolLoan.query.filter_by(tool_id=tool_id, actual_return_date=None).all():
        # Un préstamo entregado desde un apartado ya está representado por el rango de
        # ese apartado; y si el apartado es el que se está reprogramando, su préstamo
        # tampoco cuenta (si no, el apartado chocaría contra sí mismo).
        if l.reservation_id and (l.reservation_id in listed_reservations
                                 or l.reservation_id == exclude_reservation_id):
            continue
        start = l.checkout_date.date()
        end = l.expected_return_date or start
        ranges.append({
            'kind': 'prestamo',
            'start': start,
            'end': max(end, start),
            'label': f'Prestada a {l.employee_name}',
            'loan_id': l.id
        })

    return sorted(ranges, key=lambda r: r['start'])


def _find_reservation_conflict(tool_id, start_date, end_date, exclude_reservation_id=None):
    """Devuelve el primer rango que se traslapa con [start_date, end_date], o None.
    Dos rangos se traslapan si inicio_a <= fin_b y fin_a >= inicio_b."""
    for busy in _tool_busy_ranges(tool_id, exclude_reservation_id):
        if start_date <= busy['end'] and end_date >= busy['start']:
            return busy
    return None


def _tool_available_from(tool):
    """Fecha a partir de la cual la herramienta vuelve a estar libre.
    None = disponible desde hoy."""
    if tool.status == 'baja':
        return None

    open_repair = next((r for r in tool.repairs if r.status == 'en_proceso'), None)
    if open_repair:
        # Si la reparación no tiene fecha estimada de salida, no podemos prometer una fecha
        return open_repair.end_date

    ranges = _tool_busy_ranges(tool.id)
    today = now_mx().date()
    # Solo importan los compromisos que siguen vigentes hoy o a futuro
    vigentes = [r for r in ranges if r['end'] >= today]
    if not vigentes:
        return None
    return max(r['end'] for r in vigentes) + timedelta(days=1)


def _tool_areas():
    """Áreas configuradas en el catálogo de ubicaciones (tipo 'area')."""
    try:
        return (WarehouseLocation.query
                .filter_by(location_type='area', is_active=True)
                .order_by(WarehouseLocation.sort_order, WarehouseLocation.name)
                .all())
    except Exception:
        return []


def _tool_to_dict(tool):
    can_see_cost = has_perm(current_user, 'view_costs')
    available_from = _tool_available_from(tool)
    return {
        'id': tool.id,
        'code': tool.code,
        'name': tool.name,
        'serial_number': tool.serial_number or '',
        'brand': tool.brand or '',
        'model': tool.model or '',
        'tool_type': tool.tool_type or '',
        'status': tool.status,
        'status_label': tool.status_label,
        'condition': tool.condition,
        'condition_label': tool.condition_label,
        'cost': tool.cost if can_see_cost else None,
        'acquisition_date': tool.acquisition_date.strftime('%Y-%m-%d') if tool.acquisition_date else '',
        'photo_url': url_for('tool_photo', filename=tool.photo) if tool.photo else None,
        'location': tool.location or '',
        'notes': tool.notes or '',
        'available_from': available_from.strftime('%Y-%m-%d') if available_from else None,
        'total_repair_cost': tool.total_repair_cost if can_see_cost else None,
    }


# ── 2. Páginas ────────────────────────────────────────────────────────────────

@app.route('/tools')
@login_required
@permission_required('view_tools')
def tools():
    """Listado del inventario de herramientas con filtros."""
    search      = (request.args.get('search') or '').strip()
    f_status    = (request.args.get('status') or '').strip()
    f_type      = (request.args.get('type') or '').strip()
    f_condition = (request.args.get('condition') or '').strip()
    show_baja   = request.args.get('show_baja') == '1'

    query = Tool.query
    if not show_baja:
        query = query.filter(Tool.is_active == True)  # noqa: E712
    if search:
        like = f'%{search}%'
        query = query.filter(db.or_(
            Tool.code.like(like),
            Tool.name.like(like),
            Tool.serial_number.like(like),
            Tool.brand.like(like),
            Tool.model.like(like),
        ))
    if f_status:
        query = query.filter(Tool.status == f_status)
    if f_type:
        query = query.filter(Tool.tool_type == f_type)
    if f_condition:
        query = query.filter(Tool.condition == f_condition)

    tools_list = query.order_by(Tool.code).all()

    # Fecha de liberación por herramienta (para la columna "Disponible")
    available_map = {t.id: _tool_available_from(t) for t in tools_list}

    # Tipos existentes, para poblar el filtro y el datalist del formulario
    types = [t[0] for t in db.session.query(Tool.tool_type)
             .filter(Tool.tool_type.isnot(None), Tool.tool_type != '')
             .distinct().order_by(Tool.tool_type).all()]

    # Contadores del encabezado
    base = Tool.query.filter(Tool.is_active == True)  # noqa: E712
    stats = {
        'total':         base.count(),
        'disponible':    base.filter(Tool.status == 'disponible').count(),
        'prestada':      base.filter(Tool.status == 'prestada').count(),
        'en_reparacion': base.filter(Tool.status == 'en_reparacion').count(),
    }

    # Préstamos vencidos (siguen afuera y ya pasó la fecha comprometida)
    today = now_mx().date()
    stats['vencidos'] = (ToolLoan.query
                         .filter(ToolLoan.actual_return_date.is_(None),
                                 ToolLoan.expected_return_date.isnot(None),
                                 ToolLoan.expected_return_date < today)
                         .count())

    return render_template('tools.html',
                           tools=tools_list,
                           available_map=available_map,
                           types=types,
                           stats=stats,
                           areas=_tool_areas(),
                           today=today,
                           statuses=TOOL_STATUSES,
                           conditions=TOOL_CONDITIONS,
                           show_baja=show_baja)


@app.route('/tools/<int:tool_id>')
@login_required
@permission_required('view_tools')
def tool_detail(tool_id):
    """Ficha de la herramienta: datos, foto, historial de préstamos,
    historial de reparaciones y apartados."""
    tool = Tool.query.get_or_404(tool_id)

    loans = (ToolLoan.query
             .filter_by(tool_id=tool.id)
             .order_by(ToolLoan.checkout_date.desc())
             .all())
    repairs = (ToolRepair.query
               .filter_by(tool_id=tool.id)
               .order_by(ToolRepair.start_date.desc())
               .all())
    reservations = (ToolReservation.query
                    .filter_by(tool_id=tool.id)
                    .order_by(ToolReservation.start_date.desc())
                    .all())

    today = now_mx().date()
    return render_template('tool_detail.html',
                           tool=tool,
                           loans=loans,
                           repairs=repairs,
                           reservations=reservations,
                           active_loan=next((l for l in loans if l.actual_return_date is None), None),
                           open_repair=next((r for r in repairs if r.status == 'en_proceso'), None),
                           available_from=_tool_available_from(tool),
                           busy_ranges=_tool_busy_ranges(tool.id),
                           areas=_tool_areas(),
                           today=today,
                           types=[t[0] for t in db.session.query(Tool.tool_type)
                                  .filter(Tool.tool_type.isnot(None), Tool.tool_type != '')
                                  .distinct().all()],
                           statuses=TOOL_STATUSES,
                           conditions=TOOL_CONDITIONS)


@app.route('/tools/reservations')
@login_required
@permission_required('view_tools')
def tool_reservations():
    """Agenda de apartados: qué herramienta está comprometida, para qué área,
    desde cuándo y hasta cuándo."""
    f_status = (request.args.get('status') or 'vigentes').strip()
    f_area   = (request.args.get('area') or '').strip()
    f_from   = _parse_date(request.args.get('date_from'))
    f_to     = _parse_date(request.args.get('date_to'))

    query = ToolReservation.query.join(Tool)

    # El Jefe de Área solo ve los apartados de su área.
    area_propia = area_scope()
    if area_propia:
        query = query.filter(func.lower(func.trim(ToolReservation.area)) == area_propia.strip().lower())

    if f_status == 'vigentes':
        query = query.filter(ToolReservation.status.in_(['pendiente', 'en_uso']))
    elif f_status and f_status != 'todos':
        query = query.filter(ToolReservation.status == f_status)

    if f_area:
        query = query.filter(ToolReservation.area == f_area)
    if f_from:
        query = query.filter(ToolReservation.end_date >= f_from)
    if f_to:
        query = query.filter(ToolReservation.start_date <= f_to)

    reservations = query.order_by(ToolReservation.start_date, Tool.code).all()

    today = now_mx().date()
    stats = {
        'vigentes':  ToolReservation.query.filter(ToolReservation.status.in_(['pendiente', 'en_uso'])).count(),
        'hoy':       ToolReservation.query.filter(ToolReservation.status == 'pendiente',
                                                  ToolReservation.start_date == today).count(),
        'vencidos':  ToolReservation.query.filter(ToolReservation.status == 'en_uso',
                                                  ToolReservation.end_date < today).count(),
    }

    # Herramientas seleccionables al crear un apartado desde esta pantalla
    selectable = (Tool.query
                  .filter(Tool.is_active == True, Tool.status != 'baja')  # noqa: E712
                  .order_by(Tool.code)
                  .all())

    return render_template('tool_reservations.html',
                           reservations=reservations,
                           stats=stats,
                           areas=_tool_areas(),
                           tools=selectable,
                           today=today,
                           f_status=f_status,
                           f_area=f_area)


@app.route('/tools/photo/<path:filename>')
@login_required
def tool_photo(filename):
    """Sirve la foto de una herramienta desde uploads/herramientas."""
    return send_from_directory(os.path.abspath(TOOL_PHOTOS_FOLDER), filename)


# ── 3. API de herramientas ────────────────────────────────────────────────────

@app.route('/tools/add', methods=['POST'])
@login_required
@permission_required('manage_tools')
def add_tool():
    """Alta de herramienta (formulario multipart: incluye la foto)."""
    try:
        name = (request.form.get('name') or '').strip()
        if not name:
            flash('El nombre de la herramienta es obligatorio', 'danger')
            return redirect(url_for('tools'))

        serial = (request.form.get('serial_number') or '').strip() or None
        if serial and Tool.query.filter_by(serial_number=serial).first():
            flash(f'Ya existe una herramienta con el número de serie {serial}', 'warning')
            return redirect(url_for('tools'))

        code = _next_tool_code()

        try:
            photo = _save_tool_photo(request.files.get('photo'), code)
        except ValueError as e:
            flash(str(e), 'danger')
            return redirect(url_for('tools'))

        condition = (request.form.get('condition') or 'bueno').strip()
        tool = Tool(
            code=code,
            name=name,
            serial_number=serial,
            brand=(request.form.get('brand') or '').strip() or None,
            model=(request.form.get('model') or '').strip() or None,
            tool_type=(request.form.get('tool_type') or '').strip() or None,
            condition=condition if condition in TOOL_CONDITIONS else 'bueno',
            status='disponible',
            cost=_parse_float(request.form.get('cost')),
            acquisition_date=_parse_date(request.form.get('acquisition_date')),
            photo=photo,
            location=(request.form.get('location') or '').strip() or None,
            notes=(request.form.get('notes') or '').strip() or None,
            created_by=current_user.id
        )
        db.session.add(tool)
        db.session.flush()

        log_change('tool', tool.id, 'CREATE', notes=f'Alta de herramienta {code} - {name}')
        db.session.commit()

        flash(f'Herramienta {code} registrada correctamente', 'success')
        return redirect(url_for('tool_detail', tool_id=tool.id))

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error creando herramienta: {e}')
        flash(f'Error al registrar la herramienta: {e}', 'danger')
        return redirect(url_for('tools'))


@app.route('/tools/<int:tool_id>/edit', methods=['POST'])
@login_required
@permission_required('manage_tools')
def edit_tool(tool_id):
    """Edición de los datos de la herramienta."""
    tool = Tool.query.get_or_404(tool_id)
    try:
        name = (request.form.get('name') or '').strip()
        if not name:
            flash('El nombre de la herramienta es obligatorio', 'danger')
            return redirect(url_for('tool_detail', tool_id=tool.id))

        serial = (request.form.get('serial_number') or '').strip() or None
        if serial:
            dup = Tool.query.filter(Tool.serial_number == serial, Tool.id != tool.id).first()
            if dup:
                flash(f'El número de serie {serial} ya está asignado a {dup.code}', 'warning')
                return redirect(url_for('tool_detail', tool_id=tool.id))

        condition = (request.form.get('condition') or tool.condition).strip()
        new_values = {
            'name':             name,
            'serial_number':    serial,
            'brand':            (request.form.get('brand') or '').strip() or None,
            'model':            (request.form.get('model') or '').strip() or None,
            'tool_type':        (request.form.get('tool_type') or '').strip() or None,
            'condition':        condition if condition in TOOL_CONDITIONS else tool.condition,
            'cost':             _parse_float(request.form.get('cost'), tool.cost or 0),
            'acquisition_date': _parse_date(request.form.get('acquisition_date')),
            'location':         (request.form.get('location') or '').strip() or None,
            'notes':            (request.form.get('notes') or '').strip() or None,
        }

        changed = {f: (getattr(tool, f), v) for f, v in new_values.items()}
        for field, value in new_values.items():
            setattr(tool, field, value)

        # Reemplazo de foto (opcional)
        new_photo_file = request.files.get('photo')
        if new_photo_file and new_photo_file.filename:
            try:
                new_photo = _save_tool_photo(new_photo_file, tool.code)
            except ValueError as e:
                db.session.rollback()
                flash(str(e), 'danger')
                return redirect(url_for('tool_detail', tool_id=tool.id))
            old_photo = tool.photo
            tool.photo = new_photo
            changed['photo'] = (old_photo, new_photo)
            _delete_tool_photo(old_photo)

        log_change('tool', tool.id, 'UPDATE', changed_fields=changed,
                   notes=f'Edición de {tool.code}')
        db.session.commit()

        flash('Herramienta actualizada', 'success')
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error editando herramienta {tool_id}: {e}')
        flash(f'Error al actualizar: {e}', 'danger')

    return redirect(url_for('tool_detail', tool_id=tool_id))


@app.route('/api/tools/<int:tool_id>/toggle-active', methods=['POST'])
@login_required
@permission_required('manage_tools')
def toggle_tool_active(tool_id):
    """Da de baja (o reactiva) una herramienta. La baja conserva todo el historial."""
    tool = Tool.query.get_or_404(tool_id)
    try:
        data = request.get_json(silent=True) or {}

        if tool.is_active:
            if tool.active_loan:
                return jsonify({'success': False,
                                'message': 'No se puede dar de baja: la herramienta está prestada. '
                                           'Registra la devolución primero.'}), 400
            tool.is_active = False
            tool.status = 'baja'
            reason = (data.get('reason') or '').strip()
            if reason:
                tool.notes = f'{tool.notes}\n[Baja] {reason}' if tool.notes else f'[Baja] {reason}'
            # Cancelar apartados futuros que ya no se podrán cumplir
            for r in ToolReservation.query.filter(
                    ToolReservation.tool_id == tool.id,
                    ToolReservation.status.in_(['pendiente', 'en_uso'])).all():
                r.status = 'cancelada'
                r.cancelled_at = now_mx()
                r.cancel_reason = 'Herramienta dada de baja'
            msg = f'{tool.code} dada de baja'
        else:
            tool.is_active = True
            tool.status = 'disponible'
            _refresh_tool_status(tool)
            msg = f'{tool.code} reactivada'

        log_change('tool', tool.id, 'UPDATE',
                   changed_fields={'is_active': (not tool.is_active, tool.is_active)},
                   notes=msg)
        db.session.commit()
        return jsonify({'success': True, 'message': msg, 'is_active': tool.is_active})

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error en baja/alta de herramienta {tool_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/<int:tool_id>/delete', methods=['POST', 'DELETE'])
@login_required
@permission_required('delete_tools')
def delete_tool(tool_id):
    """Borrado definitivo. Solo si la herramienta no tiene historial;
    en cualquier otro caso se debe usar la baja lógica."""
    tool = Tool.query.get_or_404(tool_id)
    try:
        loans = ToolLoan.query.filter_by(tool_id=tool.id).count()
        repairs = ToolRepair.query.filter_by(tool_id=tool.id).count()
        reservations = ToolReservation.query.filter_by(tool_id=tool.id).count()

        if loans or repairs or reservations:
            return jsonify({
                'success': False,
                'message': (f'{tool.code} tiene historial ({loans} préstamos, {repairs} reparaciones, '
                            f'{reservations} apartados). Usa "Dar de baja" para conservarlo.')
            }), 400

        code, photo = tool.code, tool.photo
        log_change('tool', tool.id, 'DELETE', notes=f'Eliminación de {code}')
        db.session.delete(tool)
        db.session.commit()
        _delete_tool_photo(photo)

        return jsonify({'success': True, 'message': f'{code} eliminada'})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error eliminando herramienta {tool_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/<int:tool_id>/details')
@login_required
@permission_required('view_tools')
def api_tool_details(tool_id):
    """Datos de la herramienta + sus rangos ocupados (para modales y validaciones)."""
    tool = Tool.query.get_or_404(tool_id)
    data = _tool_to_dict(tool)
    data['busy_ranges'] = [{
        'kind': b['kind'],
        'label': b['label'],
        'start': b['start'].strftime('%Y-%m-%d'),
        'end': b['end'].strftime('%Y-%m-%d'),
    } for b in _tool_busy_ranges(tool.id)]
    return jsonify({'success': True, 'tool': data})


@app.route('/api/tools/list')
@login_required
@permission_required('view_tools')
def api_tools_list():
    """Lista compacta para dropdowns."""
    only_available = request.args.get('only_available') == '1'
    query = Tool.query.filter(Tool.is_active == True)  # noqa: E712
    if only_available:
        query = query.filter(Tool.status == 'disponible')
    return jsonify({
        'success': True,
        'tools': [{
            'id': t.id,
            'code': t.code,
            'name': t.name,
            'status': t.status,
            'status_label': t.status_label,
            'serial_number': t.serial_number or '',
        } for t in query.order_by(Tool.code).all()]
    })


@app.route('/api/tools/export')
@login_required
@permission_required('view_tools')
def export_tools():
    """Exporta el inventario de herramientas a Excel (inventario + historiales)."""
    tools_list = Tool.query.order_by(Tool.code).all()
    can_see_cost = has_perm(current_user, 'view_costs')

    inventario = []
    for t in tools_list:
        row = {
            'Código': t.code,
            'Nombre': t.name,
            'No. Serie': t.serial_number or '',
            'Marca': t.brand or '',
            'Modelo': t.model or '',
            'Tipo': t.tool_type or '',
            'Estado': t.status_label,
            'Condición': t.condition_label,
            'Fecha Adquisición': t.acquisition_date.strftime('%Y-%m-%d') if t.acquisition_date else '',
            'Ubicación': t.location or '',
            'Activa': 'Sí' if t.is_active else 'No',
        }
        if can_see_cost:
            row['Costo'] = t.cost or 0
            row['Costo Reparaciones'] = t.total_repair_cost
        inventario.append(row)

    prestamos = []
    for l in ToolLoan.query.order_by(ToolLoan.checkout_date.desc()).all():
        prestamos.append({
            'Herramienta': l.tool.code if l.tool else '',
            'Nombre': l.tool.name if l.tool else '',
            'Prestada a': l.employee_name,
            'Área': l.area or '',
            'FP': l.fp_code or '',
            'Salió': l.checkout_date.strftime('%Y-%m-%d %H:%M'),
            'Retorno Esperado': l.expected_return_date.strftime('%Y-%m-%d') if l.expected_return_date else '',
            'Regresó': l.actual_return_date.strftime('%Y-%m-%d %H:%M') if l.actual_return_date else '',
            'Estado Devolución': l.condition_on_return or '',
            'Días Fuera': l.days_out,
            'Notas': l.notes or '',
        })

    reparaciones = []
    for r in ToolRepair.query.order_by(ToolRepair.start_date.desc()).all():
        row = {
            'Herramienta': r.tool.code if r.tool else '',
            'Nombre': r.tool.name if r.tool else '',
            'Descripción': r.description,
            'Proveedor': r.provider or '',
            'Inicio': r.start_date.strftime('%Y-%m-%d') if r.start_date else '',
            'Fin': r.end_date.strftime('%Y-%m-%d') if r.end_date else '',
            'Estado': r.status,
        }
        if can_see_cost:
            row['Costo'] = r.cost or 0
        reparaciones.append(row)

    apartados = []
    for a in ToolReservation.query.order_by(ToolReservation.start_date.desc()).all():
        apartados.append({
            'Herramienta': a.tool.code if a.tool else '',
            'Nombre': a.tool.name if a.tool else '',
            'Área': a.area,
            'Responsable': a.responsible or '',
            'Requerida Desde': a.start_date.strftime('%Y-%m-%d'),
            'Regresa': a.end_date.strftime('%Y-%m-%d'),
            'Estado': a.status_label,
            'Motivo': a.purpose or '',
            'Solicitó': a.requester.full_name if a.requester else '',
        })

    timestamp = now_mx().strftime('%Y%m%d_%H%M%S')
    filename = f'inventario_herramientas_{timestamp}.xlsx'
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

    with pd.ExcelWriter(filepath, engine='openpyxl') as writer:
        pd.DataFrame(inventario).to_excel(writer, index=False, sheet_name='Herramientas')
        pd.DataFrame(prestamos).to_excel(writer, index=False, sheet_name='Préstamos')
        pd.DataFrame(reparaciones).to_excel(writer, index=False, sheet_name='Reparaciones')
        pd.DataFrame(apartados).to_excel(writer, index=False, sheet_name='Apartados')

    return send_file(filepath, as_attachment=True, download_name=filename)


# ── 4. API de préstamos ───────────────────────────────────────────────────────

@app.route('/api/tools/<int:tool_id>/loan', methods=['POST'])
@login_required
@permission_required('manage_tools')
def register_tool_loan(tool_id):
    """Registra la salida de una herramienta: a quién, cuándo salió y cuándo debe volver."""
    tool = Tool.query.get_or_404(tool_id)
    try:
        data = request.get_json(silent=True) or request.form

        if not tool.is_active or tool.status == 'baja':
            return jsonify({'success': False, 'message': f'{tool.code} está dada de baja'}), 400
        if tool.active_loan:
            return jsonify({'success': False,
                            'message': f'{tool.code} ya está prestada a {tool.active_loan.employee_name}'}), 400
        if tool.open_repair:
            return jsonify({'success': False, 'message': f'{tool.code} está en reparación'}), 400

        employee_name = (data.get('employee_name') or '').strip()
        if not employee_name:
            return jsonify({'success': False, 'message': 'Indica a quién se le presta la herramienta'}), 400

        employee_id = data.get('employee_id')
        try:
            employee_id = int(employee_id) if employee_id else None
        except (TypeError, ValueError):
            employee_id = None

        checkout = _parse_date(data.get('checkout_date'))
        checkout_dt = (datetime.combine(checkout, now_mx().time())
                       if checkout else now_mx())
        expected = _parse_date(data.get('expected_return_date'))
        if expected and expected < checkout_dt.date():
            return jsonify({'success': False,
                            'message': 'La fecha de retorno no puede ser anterior a la de salida'}), 400

        reservation_id = data.get('reservation_id')
        reservation = None
        if reservation_id:
            reservation = ToolReservation.query.get(int(reservation_id))

        loan = ToolLoan(
            tool_id=tool.id,
            employee_id=employee_id,
            employee_name=employee_name,
            area=(data.get('area') or '').strip() or None,
            fp_code=(data.get('fp_code') or '').strip() or None,
            checkout_date=checkout_dt,
            expected_return_date=expected,
            delivered_by=current_user.id,
            reservation_id=reservation.id if reservation else None,
            notes=(data.get('notes') or '').strip() or None
        )
        db.session.add(loan)

        if reservation and reservation.status == 'pendiente':
            reservation.status = 'en_uso'

        tool.status = 'prestada'
        db.session.flush()

        log_change('tool_loan', loan.id, 'CREATE',
                   notes=f'Préstamo de {tool.code} a {employee_name}')
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'{tool.code} entregada a {employee_name}',
            'loan_id': loan.id
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error registrando préstamo de herramienta {tool_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/loans/<int:loan_id>/return', methods=['POST'])
@login_required
@permission_required('manage_tools')
def return_tool_loan(loan_id):
    """Registra la devolución: cuándo regresó y en qué estado."""
    loan = ToolLoan.query.get_or_404(loan_id)
    try:
        if loan.actual_return_date:
            return jsonify({'success': False, 'message': 'Este préstamo ya fue devuelto'}), 400

        data = request.get_json(silent=True) or request.form

        return_date = _parse_date(data.get('return_date'))
        return_dt = (datetime.combine(return_date, now_mx().time())
                     if return_date else now_mx())
        if return_dt < loan.checkout_date:
            return jsonify({'success': False,
                            'message': 'La fecha de devolución no puede ser anterior a la de salida'}), 400

        condition = (data.get('condition_on_return') or 'bueno').strip()
        loan.actual_return_date = return_dt
        loan.condition_on_return = condition
        loan.received_by = current_user.id
        loan.return_notes = (data.get('return_notes') or '').strip() or None

        tool = loan.tool
        # El estado físico de la herramienta se actualiza con lo observado al recibirla
        if condition in TOOL_CONDITIONS:
            tool.condition = condition

        # Cerrar el apartado que originó el préstamo
        if loan.reservation and loan.reservation.status == 'en_uso':
            loan.reservation.status = 'completada'

        # ¿Entra directo a reparación?
        if str(data.get('send_to_repair') or '').lower() in ('1', 'true', 'on', 'yes'):
            repair = ToolRepair(
                tool_id=tool.id,
                description=(data.get('repair_description') or
                             f'Daño reportado al devolver el préstamo #{loan.id}'),
                start_date=return_dt.date(),
                status='en_proceso',
                cost=_parse_float(data.get('repair_cost')),
                provider=(data.get('repair_provider') or '').strip() or None,
                created_by=current_user.id
            )
            db.session.add(repair)
            db.session.flush()

        _refresh_tool_status(tool)

        log_change('tool_loan', loan.id, 'UPDATE',
                   changed_fields={'actual_return_date': (None, return_dt.strftime('%Y-%m-%d %H:%M'))},
                   notes=f'Devolución de {tool.code} por {loan.employee_name}')
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Devolución registrada. {tool.code}: {tool.status_label}',
            'tool_status': tool.status
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error registrando devolución {loan_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/loans/<int:loan_id>/delete', methods=['POST', 'DELETE'])
@login_required
@permission_required('delete_tools')
def delete_tool_loan(loan_id):
    """Elimina un registro de préstamo capturado por error (solo admin)."""
    loan = ToolLoan.query.get_or_404(loan_id)
    try:
        tool = loan.tool
        log_change('tool_loan', loan.id, 'DELETE',
                   notes=f'Eliminación de préstamo de {tool.code} a {loan.employee_name}')
        db.session.delete(loan)
        db.session.flush()
        _refresh_tool_status(tool)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Préstamo eliminado'})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error eliminando préstamo {loan_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


# ── 5. API de reparaciones ────────────────────────────────────────────────────

@app.route('/api/tools/<int:tool_id>/repairs', methods=['POST'])
@login_required
@permission_required('manage_tools')
def register_tool_repair(tool_id):
    """Manda la herramienta a reparación (o registra una reparación ya cerrada)."""
    tool = Tool.query.get_or_404(tool_id)
    try:
        data = request.get_json(silent=True) or request.form

        description = (data.get('description') or '').strip()
        if not description:
            return jsonify({'success': False, 'message': 'Describe la falla o el trabajo realizado'}), 400

        if tool.active_loan:
            return jsonify({'success': False,
                            'message': f'{tool.code} está prestada. Registra la devolución primero.'}), 400
        if tool.open_repair:
            return jsonify({'success': False, 'message': f'{tool.code} ya tiene una reparación en proceso'}), 400

        start = _parse_date(data.get('start_date')) or now_mx().date()
        end = _parse_date(data.get('end_date'))
        if end and end < start:
            return jsonify({'success': False,
                            'message': 'La fecha de fin no puede ser anterior a la de inicio'}), 400

        # Si viene fecha de fin, la reparación se registra ya cerrada
        status = 'completada' if end else 'en_proceso'

        repair = ToolRepair(
            tool_id=tool.id,
            description=description,
            provider=(data.get('provider') or '').strip() or None,
            cost=_parse_float(data.get('cost')),
            start_date=start,
            end_date=end,
            status=status,
            notes=(data.get('notes') or '').strip() or None,
            created_by=current_user.id
        )
        db.session.add(repair)
        db.session.flush()

        condition = (data.get('condition') or '').strip()
        if condition in TOOL_CONDITIONS:
            tool.condition = condition

        _refresh_tool_status(tool)

        log_change('tool_repair', repair.id, 'CREATE',
                   notes=f'Reparación de {tool.code}: {description[:80]}')
        db.session.commit()

        return jsonify({
            'success': True,
            'message': (f'Reparación registrada. {tool.code}: {tool.status_label}'),
            'repair_id': repair.id,
            'tool_status': tool.status
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error registrando reparación de {tool_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/repairs/<int:repair_id>/complete', methods=['POST'])
@login_required
@permission_required('manage_tools')
def complete_tool_repair(repair_id):
    """Cierra una reparación en proceso con su costo final."""
    repair = ToolRepair.query.get_or_404(repair_id)
    try:
        if repair.status != 'en_proceso':
            return jsonify({'success': False, 'message': 'Esta reparación ya está cerrada'}), 400

        data = request.get_json(silent=True) or request.form

        end = _parse_date(data.get('end_date')) or now_mx().date()
        if end < repair.start_date:
            return jsonify({'success': False,
                            'message': 'La fecha de fin no puede ser anterior a la de inicio'}), 400

        cancelled = str(data.get('cancelled') or '').lower() in ('1', 'true', 'on', 'yes')

        old_cost = repair.cost
        repair.end_date = end
        repair.status = 'cancelada' if cancelled else 'completada'
        if data.get('cost') is not None and str(data.get('cost')).strip() != '':
            repair.cost = _parse_float(data.get('cost'), repair.cost or 0)
        if (data.get('provider') or '').strip():
            repair.provider = data.get('provider').strip()
        if (data.get('notes') or '').strip():
            repair.notes = data.get('notes').strip()

        tool = repair.tool
        condition = (data.get('condition') or '').strip()
        if condition in TOOL_CONDITIONS:
            tool.condition = condition
        _refresh_tool_status(tool)

        log_change('tool_repair', repair.id, 'UPDATE',
                   changed_fields={'status': ('en_proceso', repair.status),
                                   'cost': (old_cost, repair.cost)},
                   notes=f'Cierre de reparación de {tool.code}')
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'Reparación cerrada. {tool.code}: {tool.status_label}',
            'tool_status': tool.status
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error cerrando reparación {repair_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/repairs/<int:repair_id>/delete', methods=['POST', 'DELETE'])
@login_required
@permission_required('delete_tools')
def delete_tool_repair(repair_id):
    """Elimina un registro de reparación capturado por error (solo admin)."""
    repair = ToolRepair.query.get_or_404(repair_id)
    try:
        tool = repair.tool
        log_change('tool_repair', repair.id, 'DELETE',
                   notes=f'Eliminación de reparación de {tool.code}')
        db.session.delete(repair)
        db.session.flush()
        _refresh_tool_status(tool)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Reparación eliminada'})
    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error eliminando reparación {repair_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


# ── 6. API de apartados ───────────────────────────────────────────────────────

@app.route('/api/tools/<int:tool_id>/availability')
@login_required
@permission_required('view_tools')
def api_tool_availability(tool_id):
    """Rangos ocupados de la herramienta y, si se piden fechas, si hay traslape."""
    tool = Tool.query.get_or_404(tool_id)

    start = _parse_date(request.args.get('start_date'))
    end = _parse_date(request.args.get('end_date'))
    exclude = request.args.get('exclude_reservation_id')
    exclude = int(exclude) if exclude and exclude.isdigit() else None

    busy = _tool_busy_ranges(tool.id, exclude)
    available_from = _tool_available_from(tool)

    conflict = None
    if start and end and end >= start:
        found = _find_reservation_conflict(tool.id, start, end, exclude)
        if found:
            conflict = {
                'label': found['label'],
                'start': found['start'].strftime('%Y-%m-%d'),
                'end': found['end'].strftime('%Y-%m-%d'),
            }

    return jsonify({
        'success': True,
        'tool': {'id': tool.id, 'code': tool.code, 'name': tool.name,
                 'status': tool.status, 'status_label': tool.status_label},
        'available_from': available_from.strftime('%Y-%m-%d') if available_from else None,
        'busy_ranges': [{
            'kind': b['kind'],
            'label': b['label'],
            'start': b['start'].strftime('%Y-%m-%d'),
            'end': b['end'].strftime('%Y-%m-%d'),
        } for b in busy],
        'conflict': conflict,
        'is_free': conflict is None if (start and end) else None
    })


@app.route('/api/tools/<int:tool_id>/reservations', methods=['POST'])
@login_required
@permission_required('reserve_tools')
def create_tool_reservation(tool_id):
    """Aparta una herramienta para un área en un rango de fechas.
    No requiere FP: solo el día en que debe estar lista y el día en que regresa."""
    tool = Tool.query.get_or_404(tool_id)
    try:
        data = request.get_json(silent=True) or request.form

        if not tool.is_active or tool.status == 'baja':
            return jsonify({'success': False, 'message': f'{tool.code} está dada de baja'}), 400

        area = (data.get('area') or '').strip()
        # El Jefe de Área solo aparta para la suya: si manda otra, se corrige
        # en lugar de rechazar, y si la omite se asume la propia.
        area_propia = area_scope()
        if area_propia:
            if area and not same_area(area, area_propia):
                return jsonify({'success': False,
                                'message': f'Solo puedes apartar herramienta para tu área ({area_propia}).'}), 403
            area = area_propia
        if not area:
            return jsonify({'success': False, 'message': 'Indica el área que aparta la herramienta'}), 400

        start = _parse_date(data.get('start_date'))
        end = _parse_date(data.get('end_date'))
        if not start or not end:
            return jsonify({'success': False,
                            'message': 'Indica la fecha en que se necesita y la fecha de regreso'}), 400
        if end < start:
            return jsonify({'success': False,
                            'message': 'La fecha de regreso no puede ser anterior a la fecha en que se necesita'}), 400

        conflict = _find_reservation_conflict(tool.id, start, end)
        if conflict:
            return jsonify({
                'success': False,
                'conflict': True,
                'message': (f"{tool.code} no está libre en esas fechas: {conflict['label']} "
                            f"del {conflict['start'].strftime('%d/%m/%Y')} "
                            f"al {conflict['end'].strftime('%d/%m/%Y')}."),
                'available_from': (_tool_available_from(tool).strftime('%Y-%m-%d')
                                   if _tool_available_from(tool) else None)
            }), 409

        employee_id = data.get('employee_id')
        try:
            employee_id = int(employee_id) if employee_id else None
        except (TypeError, ValueError):
            employee_id = None

        reservation = ToolReservation(
            tool_id=tool.id,
            area=area,
            responsible=(data.get('responsible') or '').strip() or None,
            employee_id=employee_id,
            start_date=start,
            end_date=end,
            purpose=(data.get('purpose') or '').strip() or None,
            notes=(data.get('notes') or '').strip() or None,
            status='pendiente',
            requested_by=current_user.id
        )
        db.session.add(reservation)
        db.session.flush()

        log_change('tool_reservation', reservation.id, 'CREATE',
                   notes=f'Apartado de {tool.code} para {area} '
                         f'({start.strftime("%d/%m/%Y")} → {end.strftime("%d/%m/%Y")})')
        db.session.commit()

        return jsonify({
            'success': True,
            'message': (f'{tool.code} apartada para {area} del {start.strftime("%d/%m/%Y")} '
                        f'al {end.strftime("%d/%m/%Y")}'),
            'reservation_id': reservation.id
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error creando apartado de {tool_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/reservations/<int:reservation_id>/update', methods=['POST'])
@login_required
@permission_required('reserve_tools')
def update_tool_reservation(reservation_id):
    """Reprograma un apartado. Quien lo creó, los almacenistas y los admins pueden moverlo."""
    reservation = ToolReservation.query.get_or_404(reservation_id)
    try:
        if not (reservation.requested_by == current_user.id or has_perm(current_user, 'manage_tools')):
            return jsonify({'success': False, 'message': 'Solo quien creó el apartado puede modificarlo'}), 403
        if reservation.status in ('completada', 'cancelada'):
            return jsonify({'success': False, 'message': 'Este apartado ya está cerrado'}), 400

        data = request.get_json(silent=True) or request.form

        start = _parse_date(data.get('start_date')) or reservation.start_date
        end = _parse_date(data.get('end_date')) or reservation.end_date
        if end < start:
            return jsonify({'success': False,
                            'message': 'La fecha de regreso no puede ser anterior a la fecha en que se necesita'}), 400

        conflict = _find_reservation_conflict(reservation.tool_id, start, end,
                                              exclude_reservation_id=reservation.id)
        if conflict:
            return jsonify({
                'success': False,
                'conflict': True,
                'message': (f"No se puede reprogramar: {conflict['label']} "
                            f"del {conflict['start'].strftime('%d/%m/%Y')} "
                            f"al {conflict['end'].strftime('%d/%m/%Y')}.")
            }), 409

        changed = {
            'start_date': (reservation.start_date, start),
            'end_date': (reservation.end_date, end),
        }
        reservation.start_date = start
        reservation.end_date = end

        # Si la herramienta ya se entregó, el préstamo abierto hereda la nueva fecha de
        # regreso; de lo contrario quedaría marcado como vencido contra una fecha vieja.
        if reservation.status == 'en_uso':
            open_loan = next((l for l in reservation.loans if l.actual_return_date is None), None)
            if open_loan:
                changed['loan_expected_return'] = (open_loan.expected_return_date, end)
                open_loan.expected_return_date = end

        if (data.get('area') or '').strip():
            changed['area'] = (reservation.area, data.get('area').strip())
            reservation.area = data.get('area').strip()
        if data.get('responsible') is not None:
            reservation.responsible = (data.get('responsible') or '').strip() or None
        if data.get('purpose') is not None:
            reservation.purpose = (data.get('purpose') or '').strip() or None
        if data.get('notes') is not None:
            reservation.notes = (data.get('notes') or '').strip() or None

        log_change('tool_reservation', reservation.id, 'UPDATE', changed_fields=changed,
                   notes=f'Reprogramación del apartado de {reservation.tool.code}')
        db.session.commit()

        return jsonify({'success': True, 'message': 'Apartado actualizado'})

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error actualizando apartado {reservation_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/reservations/<int:reservation_id>/cancel', methods=['POST'])
@login_required
@permission_required('reserve_tools')
def cancel_tool_reservation(reservation_id):
    """Cancela un apartado y libera las fechas."""
    reservation = ToolReservation.query.get_or_404(reservation_id)
    try:
        if not (reservation.requested_by == current_user.id or has_perm(current_user, 'manage_tools')):
            return jsonify({'success': False, 'message': 'Solo quien creó el apartado puede cancelarlo'}), 403
        if reservation.status in ('completada', 'cancelada'):
            return jsonify({'success': False, 'message': 'Este apartado ya está cerrado'}), 400
        if reservation.status == 'en_uso':
            return jsonify({'success': False,
                            'message': 'La herramienta ya fue entregada. Registra la devolución.'}), 400

        data = request.get_json(silent=True) or {}
        reservation.status = 'cancelada'
        reservation.cancelled_at = now_mx()
        reservation.cancel_reason = (data.get('reason') or '').strip() or None

        log_change('tool_reservation', reservation.id, 'UPDATE',
                   changed_fields={'status': ('pendiente', 'cancelada')},
                   notes=f'Cancelación del apartado de {reservation.tool.code}')
        db.session.commit()

        return jsonify({'success': True, 'message': 'Apartado cancelado'})

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error cancelando apartado {reservation_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/tools/reservations/<int:reservation_id>/deliver', methods=['POST'])
@login_required
@permission_required('manage_tools')
def deliver_tool_reservation(reservation_id):
    """Entrega la herramienta apartada: crea el préstamo y marca el apartado como en uso."""
    reservation = ToolReservation.query.get_or_404(reservation_id)
    try:
        if reservation.status != 'pendiente':
            return jsonify({'success': False,
                            'message': f'El apartado está {reservation.status_label.lower()}'}), 400

        tool = reservation.tool
        if tool.active_loan:
            return jsonify({'success': False,
                            'message': f'{tool.code} sigue prestada a {tool.active_loan.employee_name}'}), 400
        if tool.open_repair:
            return jsonify({'success': False, 'message': f'{tool.code} está en reparación'}), 400

        data = request.get_json(silent=True) or request.form
        employee_name = ((data.get('employee_name') or '').strip()
                         or reservation.responsible
                         or f'Área {reservation.area}')

        loan = ToolLoan(
            tool_id=tool.id,
            employee_id=data.get('employee_id') or reservation.employee_id,
            employee_name=employee_name,
            area=reservation.area,
            checkout_date=now_mx(),
            expected_return_date=reservation.end_date,
            delivered_by=current_user.id,
            reservation_id=reservation.id,
            notes=(data.get('notes') or '').strip() or None
        )
        db.session.add(loan)

        reservation.status = 'en_uso'
        tool.status = 'prestada'
        db.session.flush()

        log_change('tool_loan', loan.id, 'CREATE',
                   notes=f'Entrega de {tool.code} desde el apartado #{reservation.id}')
        db.session.commit()

        return jsonify({
            'success': True,
            'message': f'{tool.code} entregada a {employee_name}',
            'loan_id': loan.id
        })

    except Exception as e:
        db.session.rollback()
        app.logger.error(f'Error entregando apartado {reservation_id}: {e}')
        return jsonify({'success': False, 'message': str(e)}), 500



# Comando para ejecutar desde la línea de comandos
# Comando para ejecutar desde la línea de comandos
if __name__ == '__main__':
    import sys

    # Asegura que existan tablas mínimas antes de cualquier comando
    with app.app_context():
        try:
            db.create_all()
        except Exception as e:
            print(f"⚠️ No se pudo crear tablas antes de iniciar: {e}")

    if len(sys.argv) > 1:
        cmd = sys.argv[1].strip().lower()

        if cmd == 'sync-remote':
            with app.app_context():
                init_remote_sync()
            sys.exit(0)

        elif cmd == 'migrate-data':
            with app.app_context():
                migrate_existing_data()
            sys.exit(0)

        elif cmd == 'seed-codes':
            # Solo sembrar/asegurar códigos de verificación
            with app.app_context():
                seed_verification_codes_if_missing()
            sys.exit(0)

        elif cmd == 'init-db':
            with app.app_context():
                if init_db():
                    print("✅ Inicialización completada exitosamente")
                    # Asegurar códigos base
                    seed_verification_codes_if_missing()
                    # Preguntar si desea sincronizar con la base remota
                    try:
                        response = input("¿Desea sincronizar materiales desde la base remota? (s/n): ")
                        if response.lower() == 's':
                            init_remote_sync()
                    except EOFError:
                        # en entornos sin stdin
                        pass
                else:
                    print("❌ Error en la inicialización de la base de datos")
            sys.exit(0)

        else:
            print(f"ℹ️ Comando no reconocido: {cmd}")
            print("   Usa: python app.py [init-db | seed-codes | migrate-data | sync-remote]")
            sys.exit(1)

    # Ejecución normal del servidor
    with app.app_context():
        # Verificación segura de DB y siembra de códigos de verificación
        safe_init_db()
        seed_verification_codes_fixed()
        seed_warehouse_locations()   # ← poblar catálogo de ubicaciones/áreas

    # Iniciar scheduler de sincronización automática
    # use_reloader=False evita duplicar el scheduler en modo debug
    start_scheduler()

    app.run(debug=True, use_reloader=False)
