-- Insert 10,000 customers into iceberg.sales.customers.
-- Ids 10001 through 20000 stay clear of the sample rows 1 through 5.
-- Running this again inserts only ids that are not already in the table.

INSERT INTO iceberg.sales.customers (customer_id, full_name, email, country, signup_date)
SELECT
    id,
    element_at(
        ARRAY['Ava', 'Noah', 'Mia', 'Leo', 'Sofia', 'Liam', 'Emma', 'Omar', 'Hana', 'Jonas', 'Priya', 'Elena', 'Hugo', 'Nora', 'Felix', 'Amira', 'Luca', 'Ines', 'Owen', 'Maya'],
        mod(id, 20) + 1
    ) || ' ' || element_at(
        ARRAY['Chen', 'Patel', 'Rossi', 'Kim', 'Alvarez', 'Nguyen', 'Berg', 'Silva', 'Costa', 'Novak', 'Ibrahim', 'Sato', 'Dubois', 'Keller', 'Moreau', 'Hansen', 'Okoye', 'Reyes', 'Fischer', 'Bernard'],
        mod(id, 20) + 1
    ),
    'customer' || CAST(id AS varchar) || '@example.com',
    element_at(
        ARRAY['US', 'UK', 'IT', 'KR', 'ES', 'EG', 'DE', 'FR', 'CA', 'JP', 'AU', 'BR', 'IN', 'MX', 'NL'],
        mod(id, 15) + 1
    ),
    date_add('day', mod(id, 900), DATE '2022-01-01')
FROM UNNEST(sequence(10001, 20000)) AS customers(id)
WHERE id NOT IN (SELECT customer_id FROM iceberg.sales.customers);
