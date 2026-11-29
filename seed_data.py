import os
from sqlalchemy import create_engine, text
from dotenv import load_dotenv

load_dotenv()
engine = create_engine(os.getenv("DATABASE_URL"))

setup_sql = """
DROP TABLE IF EXISTS orders, products, customers CASCADE;

CREATE TABLE customers (
    customer_id SERIAL PRIMARY KEY,
    name VARCHAR(100),
    city VARCHAR(50),
    signup_date DATE
);

CREATE TABLE products (
    product_id SERIAL PRIMARY KEY,
    product_name VARCHAR(100),
    category VARCHAR(50),
    price NUMERIC(10, 2),
    image_url TEXT
);

CREATE TABLE orders (
    order_id SERIAL PRIMARY KEY,
    customer_id INT REFERENCES customers(customer_id),
    product_id INT REFERENCES products(product_id),
    quantity INT,
    order_date DATE
);

INSERT INTO customers (name, city, signup_date) VALUES
('Ravi Kumar', 'Visakhapatnam', '2026-01-15'),
('Sneha Reddy', 'Hyderabad', '2026-02-20'),
('Arjun Varma', 'Vijayawada', '2026-03-10'),
('Divya Nair', 'Bengaluru', '2026-04-05');

INSERT INTO products (product_name, category, price, image_url) VALUES
('iPhone 15', 'Electronics', 75000.00, 'https://m.media-amazon.com/images/I/71d7rfSl0wL._SX679_.jpg'),
('Sony Headphones', 'Accessories', 15000.00, 'https://m.media-amazon.com/images/I/51aXvjzcukL._SX679_.jpg'),
('Dell XPS Laptop', 'Electronics', 120000.00, 'https://m.media-amazon.com/images/I/710G-0251IL._SX679_.jpg'),
('Mechanical Keyboard', 'Accessories', 4500.00, 'https://m.media-amazon.com/images/I/61pUul1oDlL._SX679_.jpg');

INSERT INTO orders (customer_id, product_id, quantity, order_date) VALUES
(1, 1, 1, '2026-10-05'),
(2, 3, 1, '2026-10-12'),
(1, 2, 2, '2026-11-01'),
(3, 4, 3, '2026-11-10'),
(4, 1, 1, '2026-11-18');
"""

with engine.begin() as conn:
    conn.execute(text(setup_sql))

print("✅ Sample tables with product images inserted successfully!")