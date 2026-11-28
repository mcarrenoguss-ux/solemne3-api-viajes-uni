-- Datos ficticios para que la API no parta vacía.
-- Pegar en Cloudflare → D1 → solemne3-db → Consola → Ejecutar.
CREATE TABLE IF NOT EXISTS viajes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ruta TEXT NOT NULL,
    medio TEXT NOT NULL,
    fecha TEXT NOT NULL,
    hora_salida TEXT NOT NULL,
    duracion_min INTEGER NOT NULL,
    atraso_min INTEGER NOT NULL
);
INSERT INTO viajes (ruta, medio, fecha, hora_salida, duracion_min, atraso_min) VALUES
 ('Casa a campus Bellavista', 'Micro', '2026-11-23', '07:20', 48, 12),
 ('Casa a campus Bellavista', 'Micro', '2026-11-24', '07:20', 41, 0),
 ('Casa a campus Bellavista', 'Colectivo', '2026-11-25', '07:35', 30, 0),
 ('Casa a campus Bellavista', 'Metro', '2026-11-26', '07:10', 35, 4),
 ('Casa a campus Bellavista', 'Micro', '2026-11-27', '07:25', 62, 25);
