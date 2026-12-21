"""Deshace el costeo por capas (PEPS) para volver a sembrarlo desde cero.

El primer arranque de la versión con costeo crea una capa inicial por material con
su existencia y su costo de catálogo. Si ese costo estaba mal o en cero (pasa con
casi todas las telas), corrígelo en Materiales, corre este script y haz Reload: las
capas se vuelven a crear con los costos corregidos.

Qué borra: las capas de inventario y el costo calculado de cada salida.
Qué NO toca: movimientos, existencias, materiales, órdenes ni auditorías.

Ojo: las compras auditadas después de activar el costeo también pierden su capa;
su existencia se vuelve a sembrar con el costo de catálogo del material. Conviene
usarlo solo al principio, antes de recibir compras.

Uso:
    python3 revertir_costeo.py               # solo muestra lo que borraría
    python3 revertir_costeo.py --confirmar   # respalda en instance/ y borra
"""

import json
import os
import sys
from datetime import datetime

import pymysql

from config import Config as C

TABLAS = ('stock_movement_cost', 'inventory_cost_layer')  # en orden de borrado
CLAVE_INICIAL = 'costeo_capas_iniciales'


def main():
    confirmar = '--confirmar' in sys.argv
    conn = pymysql.connect(host=C.REMOTE_DB_HOST, port=C.REMOTE_DB_PORT,
                           user=C.REMOTE_DB_USER, password=C.REMOTE_DB_PASSWORD,
                           database=C.MAIN_SCHEMA, charset='utf8mb4',
                           cursorclass=pymysql.cursors.DictCursor)
    try:
        with conn.cursor() as cur:
            respaldo = {}
            for tabla in TABLAS:
                cur.execute(f'SELECT * FROM `{tabla}`')
                respaldo[tabla] = cur.fetchall()
                print(f'{tabla}: {len(respaldo[tabla])} registro(s)')
            cur.execute("SELECT COUNT(*) AS n FROM `inventory_cost_layer` WHERE purchase_item_id IS NOT NULL")
            compras = cur.fetchone()['n']
            if compras:
                print(f'⚠️  {compras} capa(s) vienen de compras auditadas: perderían su costo real.')
            if not confirmar:
                print('\nNo se borró nada. Agrega --confirmar para respaldar y borrar.')
                return 0

            os.makedirs('instance', exist_ok=True)
            archivo = os.path.join('instance', f"respaldo_costeo_{datetime.now():%Y%m%d_%H%M%S}.json")
            with open(archivo, 'w', encoding='utf-8') as salida:
                json.dump(respaldo, salida, default=str, ensure_ascii=False)
            print(f'Respaldo: {archivo}')

            cur.execute('SET FOREIGN_KEY_CHECKS = 0')
            for tabla in TABLAS:
                cur.execute(f'DELETE FROM `{tabla}`')
            cur.execute('SET FOREIGN_KEY_CHECKS = 1')
            cur.execute('DELETE FROM `system_config` WHERE `key` = %s', (CLAVE_INICIAL,))
        conn.commit()
        print('Listo. Haz Reload de la app para volver a crear las capas iniciales.')
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    sys.exit(main())
