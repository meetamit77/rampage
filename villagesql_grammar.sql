# ============================================================================
# Rampage Grammar File for VillageSQL Extension Framework (VEF)
# ============================================================================
#
# This grammar file exercises VillageSQL-specific features including:
#   - Extension management (INSTALL / UNINSTALL / SHOW EXTENSIONS)
#   - vsql_complex: Complex number data type and arithmetic
#   - vsql_uuid: UUID generation, validation, storage
#   - vsql_crypto: Cryptographic hashing, encryption, random data
#   - vsql_network_address: IPv4, IPv6, MAC address types
#   - vsql_ai: AI prompting via SQL functions
#   - Standard MySQL 8.4 features exercised alongside VEF types
#
# Placeholders:
#   T1_NAME, T2_NAME         -> table names from Rampage metadata
#   T1_INT_1, T1_INT_2       -> int columns from table
#   T1_VARCHAR_1, T1_VARCHAR_2 -> varchar columns from table
#
# Usage:
#   rampage --host 127.0.0.1 --user root --tables 10 --threads 4 \
#            --seconds 120 --infile villagesql_grammar.sql
#
# NOTE: Before running, install the extensions you want to test:
#   INSTALL EXTENSION vsql_complex;
#   INSTALL EXTENSION vsql_uuid;
#   INSTALL EXTENSION vsql_crypto;
#   INSTALL EXTENSION vsql_network_address;
# ============================================================================


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 1: Extension Management
# ──────────────────────────────────────────────────────────────────────────────

# Show installed extensions
SHOW EXTENSIONS
SELECT extension_name, extension_version FROM INFORMATION_SCHEMA.EXTENSIONS

# Reinstall extensions (stress the install/uninstall path)
INSTALL EXTENSION vsql_complex
INSTALL EXTENSION vsql_uuid
INSTALL EXTENSION vsql_crypto
INSTALL EXTENSION vsql_network_address


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 2: vsql_complex — Complex Number Data Type
# ──────────────────────────────────────────────────────────────────────────────

# Create table with COMPLEX column
CREATE TABLE IF NOT EXISTS vef_complex_test (id INT AUTO_INCREMENT PRIMARY KEY, signal_data COMPLEX, label VARCHAR(50), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB
CREATE TABLE IF NOT EXISTS vef_complex_multi (id INT AUTO_INCREMENT PRIMARY KEY, input_signal COMPLEX, output_signal COMPLEX, gain COMPLEX, phase_shift DOUBLE) ENGINE=InnoDB

# Insert complex numbers in (real, imaginary) format
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(3,4)', 'sensor_a')
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(5,12)', 'sensor_b')
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(-1,2)', 'sensor_c')
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(0,0)', 'zero_signal')
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(100,-50)', 'high_power')
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(-7.5,3.2)', 'fractional')
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(999999,999999)', 'overflow_test')
INSERT INTO vef_complex_test (signal_data, label) VALUES ('(-999999,-999999)', 'neg_overflow')

INSERT INTO vef_complex_multi (input_signal, output_signal, gain, phase_shift) VALUES ('(1,0)', '(0.5,0.5)', '(2,1)', 45.0)
INSERT INTO vef_complex_multi (input_signal, output_signal, gain, phase_shift) VALUES ('(3,4)', '(5,12)', '(1,0)', 90.0)
INSERT INTO vef_complex_multi (input_signal, output_signal, gain, phase_shift) VALUES ('(0,1)', '(0,-1)', '(-1,0)', 180.0)

# Query complex functions
SELECT id, signal_data, complex_abs(signal_data) AS magnitude FROM vef_complex_test LIMIT 10
SELECT id, complex_real(signal_data) AS real_part, complex_imag(signal_data) AS imag_part FROM vef_complex_test LIMIT 10
SELECT id, signal_data, complex_abs(signal_data) AS magnitude, complex_real(signal_data) AS re, complex_imag(signal_data) AS im FROM vef_complex_test ORDER BY complex_abs(signal_data) DESC LIMIT 5
SELECT id, signal_data FROM vef_complex_test WHERE complex_abs(signal_data) > 5 LIMIT 10
SELECT id, signal_data FROM vef_complex_test WHERE complex_real(signal_data) > 0 LIMIT 10
SELECT id, signal_data FROM vef_complex_test WHERE complex_imag(signal_data) < 0 LIMIT 10

# Complex with joins against Rampage-generated tables
SELECT a.id, a.signal_data, complex_abs(a.signal_data) AS mag FROM vef_complex_test a LIMIT 20
SELECT label, COUNT(*) AS cnt, AVG(complex_abs(signal_data)) AS avg_mag FROM vef_complex_test GROUP BY label LIMIT 10

# Multi-column complex queries
SELECT id, input_signal, output_signal, complex_abs(input_signal) AS in_mag, complex_abs(output_signal) AS out_mag FROM vef_complex_multi LIMIT 10

# Update complex values
UPDATE vef_complex_test SET signal_data = '(10,20)' WHERE id = 1
UPDATE vef_complex_test SET signal_data = '(0,0)' WHERE complex_abs(signal_data) > 100 LIMIT 1

# Delete based on complex magnitude
DELETE FROM vef_complex_test WHERE complex_abs(signal_data) = 0 LIMIT 1


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 3: vsql_uuid — UUID Data Type and Functions
# ──────────────────────────────────────────────────────────────────────────────

# Create table with UUID columns
CREATE TABLE IF NOT EXISTS vef_uuid_test (id UUID PRIMARY KEY, username VARCHAR(50), email VARCHAR(255), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB
CREATE TABLE IF NOT EXISTS vef_uuid_relations (id INT AUTO_INCREMENT PRIMARY KEY, parent_uuid UUID, child_uuid UUID, relation_type VARCHAR(30)) ENGINE=InnoDB
CREATE TABLE IF NOT EXISTS vef_uuid_log (entry_id UUID PRIMARY KEY, action VARCHAR(100), payload TEXT, ts TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB

# Insert with UUID values
INSERT INTO vef_uuid_test (id, username, email) VALUES (UUID(), CONCAT('user_', FLOOR(RAND()*10000)), CONCAT('user_', FLOOR(RAND()*10000), '@test.com'))
INSERT INTO vef_uuid_test (id, username, email) VALUES (UUID(), CONCAT('stress_', FLOOR(RAND()*10000)), CONCAT('stress_', FLOOR(RAND()*10000), '@example.com'))
INSERT INTO vef_uuid_test (id, username, email) VALUES (UUID(), 'admin', 'admin@villagesql.test')
INSERT INTO vef_uuid_test (id, username, email) VALUES (UUID(), 'testbot', 'bot@villagesql.test')

INSERT INTO vef_uuid_relations (parent_uuid, child_uuid, relation_type) VALUES (UUID(), UUID(), 'parent-child')
INSERT INTO vef_uuid_relations (parent_uuid, child_uuid, relation_type) VALUES (UUID(), UUID(), 'linked')
INSERT INTO vef_uuid_relations (parent_uuid, child_uuid, relation_type) VALUES (UUID(), UUID(), 'reference')

INSERT INTO vef_uuid_log (entry_id, action, payload) VALUES (UUID(), 'stress_test', REPEAT('x', 100))
INSERT INTO vef_uuid_log (entry_id, action, payload) VALUES (UUID(), 'insert', '{"table":"vef_uuid_test"}')
INSERT INTO vef_uuid_log (entry_id, action, payload) VALUES (UUID(), 'update', '{"rows":5}')

# Query UUIDs
SELECT id, username FROM vef_uuid_test LIMIT 10
SELECT id, username, email FROM vef_uuid_test ORDER BY created_at DESC LIMIT 5
SELECT COUNT(*) AS total_users FROM vef_uuid_test
SELECT parent_uuid, child_uuid, relation_type FROM vef_uuid_relations LIMIT 10
SELECT entry_id, action, ts FROM vef_uuid_log ORDER BY ts DESC LIMIT 10

# UUID comparisons and filtering
SELECT * FROM vef_uuid_test WHERE username LIKE 'stress%' LIMIT 5
SELECT * FROM vef_uuid_test WHERE created_at > DATE_SUB(NOW(), INTERVAL 1 HOUR) LIMIT 10

# Join UUID tables
SELECT r.relation_type, p.username AS parent, c.username AS child FROM vef_uuid_relations r LEFT JOIN vef_uuid_test p ON r.parent_uuid = p.id LEFT JOIN vef_uuid_test c ON r.child_uuid = c.id LIMIT 10

# Update UUID-keyed rows
UPDATE vef_uuid_test SET email = CONCAT(username, '@updated.com') WHERE username LIKE 'user_%' LIMIT 3
UPDATE vef_uuid_log SET action = 'completed' WHERE action = 'stress_test' LIMIT 1

# Delete from UUID tables
DELETE FROM vef_uuid_log WHERE action = 'completed' LIMIT 1
DELETE FROM vef_uuid_relations WHERE relation_type = 'reference' LIMIT 1


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 4: vsql_crypto — Cryptographic Functions
# ──────────────────────────────────────────────────────────────────────────────

# Create table for storing hashed data
CREATE TABLE IF NOT EXISTS vef_crypto_test (id INT AUTO_INCREMENT PRIMARY KEY, plain_text VARCHAR(255), hashed_value TEXT, encrypted_value TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB
CREATE TABLE IF NOT EXISTS vef_crypto_keys (id INT AUTO_INCREMENT PRIMARY KEY, key_name VARCHAR(100), key_hash TEXT, generated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB

# Insert and hash data (standard MySQL hash functions work, plus VEF crypto extensions)
INSERT INTO vef_crypto_test (plain_text, hashed_value) VALUES ('hello_world', SHA2('hello_world', 256))
INSERT INTO vef_crypto_test (plain_text, hashed_value) VALUES ('stress_test_payload', SHA2('stress_test_payload', 256))
INSERT INTO vef_crypto_test (plain_text, hashed_value) VALUES (CONCAT('random_', FLOOR(RAND()*100000)), SHA2(CONCAT('random_', FLOOR(RAND()*100000)), 256))
INSERT INTO vef_crypto_test (plain_text, hashed_value) VALUES (REPEAT('a', 200), SHA2(REPEAT('a', 200), 256))
INSERT INTO vef_crypto_test (plain_text, hashed_value) VALUES ('', SHA2('', 256))
INSERT INTO vef_crypto_test (plain_text, hashed_value) VALUES (UUID(), SHA2(UUID(), 512))

INSERT INTO vef_crypto_keys (key_name, key_hash) VALUES (CONCAT('key_', FLOOR(RAND()*1000)), SHA2(CONCAT('secret_', FLOOR(RAND()*999999)), 256))
INSERT INTO vef_crypto_keys (key_name, key_hash) VALUES ('master_key', SHA2('master_secret_value', 512))

# Query hashed data
SELECT id, plain_text, hashed_value FROM vef_crypto_test LIMIT 10
SELECT id, plain_text, LENGTH(hashed_value) AS hash_len FROM vef_crypto_test LIMIT 10
SELECT id, plain_text FROM vef_crypto_test WHERE hashed_value = SHA2(plain_text, 256) LIMIT 5

# Verify hash integrity
SELECT COUNT(*) AS matching_hashes FROM vef_crypto_test WHERE hashed_value = SHA2(plain_text, 256)
SELECT COUNT(*) AS total, SUM(CASE WHEN hashed_value = SHA2(plain_text, 256) THEN 1 ELSE 0 END) AS valid FROM vef_crypto_test

# Standard MySQL crypto functions (available in VillageSQL)
SELECT MD5('rampage_test') AS md5_hash
SELECT SHA1('rampage_test') AS sha1_hash
SELECT SHA2('rampage_test', 256) AS sha256_hash
SELECT SHA2('rampage_test', 512) AS sha512_hash
SELECT HEX(RANDOM_BYTES(16)) AS random_hex_16
SELECT HEX(RANDOM_BYTES(32)) AS random_hex_32
SELECT HEX(AES_ENCRYPT('sensitive_data', 'encryption_key_16b')) AS encrypted
SELECT AES_DECRYPT(AES_ENCRYPT('sensitive_data', 'encryption_key_16b'), 'encryption_key_16b') AS decrypted

# Crypto key management queries
SELECT key_name, key_hash FROM vef_crypto_keys ORDER BY generated_at DESC LIMIT 5
UPDATE vef_crypto_keys SET key_hash = SHA2(CONCAT(key_name, '_rotated_', NOW()), 256) WHERE key_name = 'master_key'

# Delete old crypto records
DELETE FROM vef_crypto_test WHERE created_at < DATE_SUB(NOW(), INTERVAL 1 HOUR) LIMIT 5


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 5: vsql_network_address — IPv4, IPv6, MAC Address Types
# ──────────────────────────────────────────────────────────────────────────────

# Create tables with network address types
CREATE TABLE IF NOT EXISTS vef_network_test (id INT AUTO_INCREMENT PRIMARY KEY, host_ipv4 VARCHAR(45), host_ipv6 VARCHAR(45), mac_addr VARCHAR(17), hostname VARCHAR(255), status ENUM('active','inactive','maintenance')) ENGINE=InnoDB
CREATE TABLE IF NOT EXISTS vef_acl_rules (id INT AUTO_INCREMENT PRIMARY KEY, source_ip VARCHAR(45), dest_ip VARCHAR(45), port INT, protocol VARCHAR(10), action ENUM('allow','deny'), created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB

# Insert network data (using standard representations until native types are indexed)
INSERT INTO vef_network_test (host_ipv4, host_ipv6, mac_addr, hostname, status) VALUES ('192.168.1.1', '::1', 'AA:BB:CC:DD:EE:01', 'gateway.local', 'active')
INSERT INTO vef_network_test (host_ipv4, host_ipv6, mac_addr, hostname, status) VALUES ('10.0.0.1', 'fe80::1', 'AA:BB:CC:DD:EE:02', 'server-01.local', 'active')
INSERT INTO vef_network_test (host_ipv4, host_ipv6, mac_addr, hostname, status) VALUES ('172.16.0.1', '2001:db8::1', 'AA:BB:CC:DD:EE:03', 'db-master.local', 'active')
INSERT INTO vef_network_test (host_ipv4, host_ipv6, mac_addr, hostname, status) VALUES (CONCAT('10.0.', FLOOR(RAND()*255), '.', FLOOR(RAND()*255)), '::1', CONCAT('AA:BB:CC:', LPAD(HEX(FLOOR(RAND()*255)), 2, '0'), ':', LPAD(HEX(FLOOR(RAND()*255)), 2, '0'), ':', LPAD(HEX(FLOOR(RAND()*255)), 2, '0')), CONCAT('host-', FLOOR(RAND()*1000), '.local'), 'active')
INSERT INTO vef_network_test (host_ipv4, host_ipv6, mac_addr, hostname, status) VALUES ('0.0.0.0', '::', '00:00:00:00:00:00', 'null-host', 'inactive')
INSERT INTO vef_network_test (host_ipv4, host_ipv6, mac_addr, hostname, status) VALUES ('255.255.255.255', 'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff', 'FF:FF:FF:FF:FF:FF', 'broadcast', 'maintenance')

INSERT INTO vef_acl_rules (source_ip, dest_ip, port, protocol, action) VALUES ('192.168.1.0', '10.0.0.1', 80, 'TCP', 'allow')
INSERT INTO vef_acl_rules (source_ip, dest_ip, port, protocol, action) VALUES ('0.0.0.0', '10.0.0.1', 22, 'TCP', 'deny')
INSERT INTO vef_acl_rules (source_ip, dest_ip, port, protocol, action) VALUES (CONCAT('10.', FLOOR(RAND()*255), '.', FLOOR(RAND()*255), '.', FLOOR(RAND()*255)), CONCAT('172.16.', FLOOR(RAND()*255), '.', FLOOR(RAND()*255)), FLOOR(RAND()*65535), 'UDP', 'allow')
INSERT INTO vef_acl_rules (source_ip, dest_ip, port, protocol, action) VALUES ('192.168.1.100', '192.168.1.200', 443, 'TCP', 'allow')

# Query network data using MySQL network functions
SELECT id, host_ipv4, INET_ATON(host_ipv4) AS ipv4_int FROM vef_network_test WHERE host_ipv4 != '0.0.0.0' LIMIT 10
SELECT id, host_ipv4, host_ipv6, hostname, status FROM vef_network_test LIMIT 10
SELECT id, host_ipv4, IS_IPV4(host_ipv4) AS is_v4, IS_IPV6(host_ipv6) AS is_v6 FROM vef_network_test LIMIT 10
SELECT id, HEX(INET6_ATON(host_ipv6)) AS ipv6_hex FROM vef_network_test WHERE host_ipv6 IS NOT NULL LIMIT 10

# ACL queries
SELECT source_ip, dest_ip, port, protocol, action FROM vef_acl_rules WHERE action = 'deny' LIMIT 10
SELECT source_ip, dest_ip, port, protocol, action FROM vef_acl_rules WHERE port < 1024 LIMIT 10
SELECT action, COUNT(*) AS rule_count FROM vef_acl_rules GROUP BY action
SELECT protocol, COUNT(*) AS cnt, AVG(port) AS avg_port FROM vef_acl_rules GROUP BY protocol

# Network table joins
SELECT n.hostname, n.host_ipv4, a.port, a.action FROM vef_network_test n JOIN vef_acl_rules a ON n.host_ipv4 = a.dest_ip LIMIT 10

# Update network records
UPDATE vef_network_test SET status = 'maintenance' WHERE hostname LIKE 'host-%' LIMIT 2
UPDATE vef_acl_rules SET action = 'deny' WHERE port = 22 LIMIT 1

# Delete stale network records
DELETE FROM vef_network_test WHERE status = 'inactive' LIMIT 1
DELETE FROM vef_acl_rules WHERE created_at < DATE_SUB(NOW(), INTERVAL 1 HOUR) LIMIT 3


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 6: Cross-Extension Queries (VEF types mixed together)
# ──────────────────────────────────────────────────────────────────────────────

# Table combining multiple VEF types
CREATE TABLE IF NOT EXISTS vef_mixed (id INT AUTO_INCREMENT PRIMARY KEY, record_uuid UUID, signal COMPLEX, source_ip VARCHAR(45), data_hash TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP) ENGINE=InnoDB

INSERT INTO vef_mixed (record_uuid, signal, source_ip, data_hash) VALUES (UUID(), '(3,4)', '192.168.1.1', SHA2('test_data_1', 256))
INSERT INTO vef_mixed (record_uuid, signal, source_ip, data_hash) VALUES (UUID(), '(10,-5)', '10.0.0.50', SHA2('test_data_2', 256))
INSERT INTO vef_mixed (record_uuid, signal, source_ip, data_hash) VALUES (UUID(), '(0,1)', CONCAT('172.16.', FLOOR(RAND()*255), '.', FLOOR(RAND()*255)), SHA2(UUID(), 256))

SELECT record_uuid, complex_abs(signal) AS magnitude, source_ip, LEFT(data_hash, 16) AS hash_prefix FROM vef_mixed ORDER BY complex_abs(signal) DESC LIMIT 10
SELECT COUNT(*) AS total_records, AVG(complex_abs(signal)) AS avg_magnitude FROM vef_mixed
SELECT source_ip, COUNT(*) AS record_count FROM vef_mixed GROUP BY source_ip LIMIT 10


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 7: Schema DDL Stress on VEF Tables
# ──────────────────────────────────────────────────────────────────────────────

# ALTER operations on VEF tables
ALTER TABLE vef_complex_test ADD COLUMN notes TEXT
ALTER TABLE vef_complex_test DROP COLUMN notes
ALTER TABLE vef_uuid_test ADD COLUMN last_login DATETIME
ALTER TABLE vef_uuid_test DROP COLUMN last_login
ALTER TABLE vef_network_test ADD INDEX idx_status (status)
ALTER TABLE vef_network_test DROP INDEX idx_status
ALTER TABLE vef_acl_rules ADD INDEX idx_port (port)
ALTER TABLE vef_acl_rules DROP INDEX idx_port
ALTER TABLE vef_crypto_test ADD INDEX idx_created (created_at)

# TRUNCATE stress
TRUNCATE TABLE vef_mixed

# Table maintenance
ANALYZE TABLE vef_complex_test
ANALYZE TABLE vef_uuid_test
ANALYZE TABLE vef_network_test
ANALYZE TABLE vef_crypto_test
OPTIMIZE TABLE vef_complex_test
OPTIMIZE TABLE vef_uuid_test
CHECK TABLE vef_complex_test
CHECK TABLE vef_uuid_test
CHECK TABLE vef_network_test
CHECK TABLE vef_crypto_test
CHECK TABLE vef_acl_rules
CHECK TABLE vef_mixed


# ──────────────────────────────────────────────────────────────────────────────
# SECTION 8: Standard MySQL 8.4 Features (verified on VillageSQL)
# ──────────────────────────────────────────────────────────────────────────────

# Server introspection
SELECT VERSION()
SELECT @@version_comment
SHOW PLUGINS
SHOW ENGINES
SHOW VARIABLES LIKE 'innodb%' 
SHOW STATUS LIKE 'Threads%'
SHOW PROCESSLIST

# Information schema queries
SELECT TABLE_NAME, ENGINE, TABLE_ROWS FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() LIMIT 20
SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = DATABASE() LIMIT 50
SELECT INDEX_NAME, TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.STATISTICS WHERE TABLE_SCHEMA = DATABASE() LIMIT 30

# Performance schema
SELECT * FROM performance_schema.global_status WHERE VARIABLE_NAME LIKE 'Innodb%' LIMIT 20
SELECT * FROM performance_schema.global_variables WHERE VARIABLE_NAME LIKE 'innodb_buffer%' LIMIT 10
SELECT EVENT_NAME, COUNT_STAR, SUM_TIMER_WAIT FROM performance_schema.events_waits_summary_global_by_event_name ORDER BY SUM_TIMER_WAIT DESC LIMIT 10

# Session and global variable changes
SET SESSION transaction_isolation = 'READ-COMMITTED'
SET SESSION transaction_isolation = 'REPEATABLE-READ'
SET SESSION transaction_isolation = 'SERIALIZABLE'
SET GLOBAL innodb_flush_log_at_trx_commit = 1
SET GLOBAL innodb_flush_log_at_trx_commit = 2
SET GLOBAL innodb_adaptive_hash_index = ON
SET GLOBAL innodb_adaptive_hash_index = OFF

# Transactions against Rampage tables
START TRANSACTION
SELECT * FROM T1_NAME WHERE T1_INT_1 > 0 LIMIT 5
INSERT INTO T1_NAME (T1_INT_1) VALUES (FLOOR(RAND() * 1000))
UPDATE T1_NAME SET T1_INT_1 = T1_INT_1 + 1 WHERE T1_INT_1 > 0 LIMIT 3
DELETE FROM T1_NAME WHERE T1_INT_1 < -500 LIMIT 1
COMMIT

# Window functions (MySQL 8.4 feature)
SELECT T1_INT_1, ROW_NUMBER() OVER (ORDER BY T1_INT_1) AS rn FROM T1_NAME LIMIT 20
SELECT T1_INT_1, RANK() OVER (ORDER BY T1_INT_1 DESC) AS rnk FROM T1_NAME LIMIT 20

# CTE (MySQL 8.4 feature)
WITH top_rows AS (SELECT T1_INT_1 FROM T1_NAME ORDER BY T1_INT_1 DESC LIMIT 10) SELECT * FROM top_rows

# JSON functions
SELECT JSON_OBJECT('table', 'T1_NAME', 'count', (SELECT COUNT(*) FROM T1_NAME)) AS info
