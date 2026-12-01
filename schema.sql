-- SupleMix database (PostgreSQL). Tables are also created automatically when the app starts.
-- Tables: tbl_user, nutrition_target_tbl, nutrition_log_tbl, mix_tbl

CREATE TABLE tbl_user (
	user_id SERIAL NOT NULL, 
	username VARCHAR(500) NOT NULL, 
	password VARCHAR(100) NOT NULL, 
	email VARCHAR(500) NOT NULL, 
	role VARCHAR(10) NOT NULL, 
	gender VARCHAR(6), 
	weight FLOAT NOT NULL, 
	height FLOAT NOT NULL, 
	birth_date DATE, 
	workout_routine VARCHAR(500), 
	goal VARCHAR(100), 
	PRIMARY KEY (user_id), 
	UNIQUE (username), 
	UNIQUE (email)
);

CREATE TABLE mix_tbl (
	mix_id SERIAL NOT NULL, 
	user_id INTEGER NOT NULL, 
	mix_name VARCHAR(200) NOT NULL, 
	mix_date DATE NOT NULL, 
	mix_time VARCHAR(5) NOT NULL, 
	whey_protein FLOAT NOT NULL, 
	creatine FLOAT NOT NULL, 
	preworkout FLOAT NOT NULL, 
	auto_dispense BOOLEAN NOT NULL, 
	PRIMARY KEY (mix_id), 
	FOREIGN KEY(user_id) REFERENCES tbl_user (user_id)
);

CREATE INDEX ix_mix_tbl_user_id ON mix_tbl (user_id);

CREATE TABLE nutrition_log_tbl (
	id SERIAL NOT NULL, 
	user_id INTEGER NOT NULL, 
	meal_name VARCHAR(200) NOT NULL, 
	log_date DATE NOT NULL, 
	log_time VARCHAR(5) NOT NULL, 
	calories FLOAT NOT NULL, 
	protein FLOAT NOT NULL, 
	carbs FLOAT NOT NULL, 
	fat FLOAT NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(user_id) REFERENCES tbl_user (user_id)
);

CREATE INDEX ix_nutrition_log_tbl_user_id ON nutrition_log_tbl (user_id);

CREATE TABLE nutrition_target_tbl (
	nutrition_target_id SERIAL NOT NULL, 
	user_id INTEGER NOT NULL, 
	calories FLOAT NOT NULL, 
	protein FLOAT NOT NULL, 
	carbs FLOAT NOT NULL, 
	fat FLOAT NOT NULL, 
	PRIMARY KEY (nutrition_target_id), 
	UNIQUE (user_id), 
	FOREIGN KEY(user_id) REFERENCES tbl_user (user_id)
);

-- Support chat (created automatically when the app starts)
CREATE TABLE chat_message_tbl (id SERIAL PRIMARY KEY, customer_id INTEGER NOT NULL REFERENCES tbl_user(user_id), sender VARCHAR(10) NOT NULL, body VARCHAR(2000) NOT NULL, created_at TIMESTAMP NOT NULL);
CREATE INDEX ix_chat_message_tbl_customer_id ON chat_message_tbl (customer_id);
CREATE TABLE admin_presence_tbl (user_id INTEGER PRIMARY KEY REFERENCES tbl_user(user_id), last_seen TIMESTAMP NOT NULL);

-- Consent records (added with the Terms / Privacy update; also added automatically when the app starts)
ALTER TABLE tbl_user ADD COLUMN terms_version VARCHAR(20);
ALTER TABLE tbl_user ADD COLUMN terms_accepted_at TIMESTAMP;
ALTER TABLE tbl_user ADD COLUMN consent_health_at TIMESTAMP;

-- Admin audit trail (created automatically when the app starts)
CREATE TABLE audit_log_tbl (id SERIAL PRIMARY KEY, admin_id INTEGER NOT NULL REFERENCES tbl_user(user_id), action VARCHAR(40) NOT NULL, target_id INTEGER, created_at TIMESTAMP NOT NULL);
CREATE INDEX ix_audit_log_tbl_admin_id ON audit_log_tbl (admin_id);

-- Admin trusted browsers, 7 days (created automatically when the app starts)
CREATE TABLE trusted_device_tbl (id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES tbl_user(user_id), token_hash VARCHAR(64) NOT NULL UNIQUE, created_at TIMESTAMP NOT NULL, expires_at TIMESTAMP NOT NULL);
CREATE INDEX ix_trusted_device_tbl_user_id ON trusted_device_tbl (user_id);
