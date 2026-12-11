-- PicoDB demo:  python -m picodb demo.db < examples/demo.sql
DROP TABLE IF EXISTS orders;
DROP TABLE IF EXISTS customers;

CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, city TEXT, email TEXT UNIQUE);
CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL, amount REAL, status TEXT);
CREATE INDEX idx_orders_customer ON orders (customer_id);
CREATE INDEX idx_orders_amount ON orders (amount);

BEGIN;
INSERT INTO customers VALUES
  (1, 'Asha',   'Bengaluru', 'asha@example.com'),
  (2, 'Rahul',  'Pune',      'rahul@example.com'),
  (3, 'Meera',  'Bengaluru', 'meera@example.com'),
  (4, 'Vikram', 'Delhi',     NULL);
INSERT INTO orders VALUES
  (1, 1, 1200.0, 'paid'), (2, 1,  350.5, 'paid'), (3, 2, 999.0, 'refunded'),
  (4, 3,   75.0, 'paid'), (5, 3, 4200.0, 'pending'), (6, 4, 15.0, 'paid'),
  (7, 2,  640.0, 'paid'), (8, 1,   NULL, 'pending');
COMMIT;

-- Aggregation with HAVING and ordering by alias
SELECT customer_id, COUNT(*) AS orders, SUM(amount) AS total
FROM orders WHERE status = 'paid'
GROUP BY customer_id HAVING total > 100 ORDER BY total DESC;

-- The planner picks the index on amount for this range query
EXPLAIN SELECT id, amount FROM orders WHERE amount BETWEEN 500 AND 2000 AND status != 'refunded';
SELECT id, amount FROM orders WHERE amount BETWEEN 500 AND 2000 AND status != 'refunded' ORDER BY amount;

-- Joins: the planner probes the primary-key index for each order
EXPLAIN SELECT c.name, SUM(o.amount) FROM orders o JOIN customers c ON c.id = o.customer_id GROUP BY c.name;
SELECT c.name, c.city, COUNT(o.id) AS orders, SUM(o.amount) AS spent
FROM customers c LEFT JOIN orders o ON o.customer_id = c.id AND o.status = 'paid'
GROUP BY c.name, c.city ORDER BY spent DESC;

-- Three-valued NULL logic: the NULL amount matches neither branch
SELECT COUNT(*) FROM orders WHERE amount > 100 OR amount <= 100;

-- Constraints are enforced, and the failed statement changes nothing
INSERT INTO customers VALUES (5, 'Copycat', 'Mumbai', 'asha@example.com');

-- Rolled-back work disappears
BEGIN;
DELETE FROM orders;
ROLLBACK;
SELECT COUNT(*) AS still_there FROM orders;

SELECT UPPER(name) AS shout, LENGTH(name) AS len, COALESCE(email, '(none)') AS email
FROM customers WHERE city IN ('Bengaluru', 'Delhi') ORDER BY name;
