-- Apertura de EF editable: informes por fecha de sello, correcciones sobre remesas y auditoria.
-- La app crea estas tablas sola la primera vez que se abre el informe; este archivo queda como referencia.

CREATE TABLE IF NOT EXISTS apef_filas (
    id INT AUTO_INCREMENT PRIMARY KEY,
    remesa_id INT NULL,
    divisa VARCHAR(3) NOT NULL DEFAULT 'ARS',
    local VARCHAR(60) NULL,
    fecha DATE NULL,
    caja VARCHAR(20) NULL,
    turno VARCHAR(50) NULL,
    nro_remesa VARCHAR(50) NULL,
    precinto VARCHAR(50) NULL,
    monto DECIMAL(15,2) NULL,
    conversion DECIMAL(15,2) NULL,
    observacion VARCHAR(255) NULL,
    excluida TINYINT NOT NULL DEFAULT 0,
    creado_por VARCHAR(80) NULL,
    creado_en DATETIME NULL,
    modificado_por VARCHAR(80) NULL,
    modificado_en DATETIME NULL,
    UNIQUE KEY uk_apef_remesa (remesa_id),
    KEY idx_apef_fecha (divisa, fecha)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS apef_informes (
    id INT AUTO_INCREMENT PRIMARY KEY,
    divisa VARCHAR(3) NOT NULL,
    fecha_sello DATE NOT NULL,
    desde DATE NOT NULL,
    hasta DATE NOT NULL,
    estado VARCHAR(10) NOT NULL DEFAULT 'abierto',
    creado_por VARCHAR(80) NULL,
    creado_en DATETIME NULL,
    enviado_por VARCHAR(80) NULL,
    enviado_en DATETIME NULL,
    snapshot LONGTEXT NULL,
    UNIQUE KEY uk_apef_informe (divisa, fecha_sello)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS apef_informe_locales (
    informe_id INT NOT NULL,
    local VARCHAR(60) NOT NULL,
    saldo_anterior DECIMAL(15,2) NULL,
    PRIMARY KEY (informe_id, local)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS apef_informe_quedan (
    informe_id INT NOT NULL,
    clave VARCHAR(20) NOT NULL,
    queda TINYINT NOT NULL,
    PRIMARY KEY (informe_id, clave)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS apef_informe_rezagadas (
    informe_id INT NOT NULL,
    clave VARCHAR(20) NOT NULL,
    local VARCHAR(60) NOT NULL,
    fecha DATE NULL,
    nro_remesa VARCHAR(50) NULL,
    diferencia DECIMAL(15,2) NOT NULL,
    PRIMARY KEY (informe_id, clave)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

CREATE TABLE IF NOT EXISTS apef_auditoria (
    id BIGINT AUTO_INCREMENT PRIMARY KEY,
    informe_id INT NULL,
    fila_id INT NULL,
    remesa_id INT NULL,
    divisa VARCHAR(3) NULL,
    local VARCHAR(60) NULL,
    fecha DATE NULL,
    nro_remesa VARCHAR(50) NULL,
    accion VARCHAR(20) NOT NULL,
    campo VARCHAR(30) NULL,
    valor_anterior VARCHAR(255) NULL,
    valor_nuevo VARCHAR(255) NULL,
    usuario VARCHAR(80) NULL,
    fecha_hora DATETIME NOT NULL,
    KEY idx_apefaud_informe (informe_id),
    KEY idx_apefaud_fila (fila_id),
    KEY idx_apefaud_remesa (remesa_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;
