import os
import sqlite3
import pdfplumber
import pandas as pd
from datetime import datetime, timedelta
from flask import Flask, request, render_template, redirect, url_for, flash, jsonify
from werkzeug.utils import secure_filename
import tempfile
import re

app = Flask(__name__)
app.secret_key = os.environ.get('SESSION_SECRET', 'dev-secret-key')

# Configuration
UPLOAD_FOLDER = 'uploads'
ALLOWED_EXTENSIONS = {'pdf'}
DATABASE_PATH = 'bank_statements.db'

# Create upload folder if it doesn't exist
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

def allowed_file(filename):
    """Check if the uploaded file is a PDF."""
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def init_database():
    """Initialize the SQLite database with the required schema."""
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS balance_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month INTEGER NOT NULL,
            year INTEGER NOT NULL,
            date_checked INTEGER NOT NULL,
            actual_date_used TEXT NOT NULL,
            balance REAL NOT NULL,
            credit_amount REAL DEFAULT 0,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Add credit_amount column to existing databases if it doesn't exist
    try:
        cursor.execute("SELECT credit_amount FROM balance_records LIMIT 1")
    except sqlite3.OperationalError:
        # Column doesn't exist, add it
        cursor.execute("ALTER TABLE balance_records ADD COLUMN credit_amount REAL DEFAULT 0")
    
    conn.commit()
    conn.close()

def parse_pdf_content(file_path):
    """Parse PDF content to extract transaction data and balances."""
    transactions = []
    
    try:
        with pdfplumber.open(file_path) as pdf:
            for page_num, page in enumerate(pdf.pages):
                text = page.extract_text()
                if not text:
                    continue
                
                # Extract tables if available with header awareness
                tables = page.extract_tables()
                if tables:
                    for table in tables:
                        if len(table) > 1:  # Must have header and data rows
                            # Analyze headers to map columns
                            header_mapping = analyze_table_headers(table[0])
                            
                            # Process if we can identify debit OR credit column
                            if header_mapping.get('debit_col') is not None or header_mapping.get('credit_col') is not None:
                                for row in table[1:]:  # Skip header row
                                    if row and len(row) >= 2:
                                        parsed_row = parse_transaction_row_with_headers(row, header_mapping)
                                        if parsed_row:
                                            transactions.append(parsed_row)
                            else:
                                # Fallback to old method only if no header mapping found
                                for row in table:
                                    if row and len(row) >= 3:  # Minimum columns expected
                                        parsed_row = parse_transaction_row(row)
                                        if parsed_row:
                                            transactions.append(parsed_row)
                
                # Also try to parse from text lines as fallback
                lines = text.split('\n')
                for line in lines:
                    parsed_line = parse_transaction_line(line)
                    if parsed_line:
                        transactions.append(parsed_line)
    
    except Exception as e:
        print(f"Error parsing PDF: {str(e)}")
        return []
    
    # Remove duplicates and sort by date
    unique_transactions = []
    seen = set()
    for transaction in transactions:
        key = (transaction['date'], transaction['balance'])
        if key not in seen:
            seen.add(key)
            unique_transactions.append(transaction)
    
    return sorted(unique_transactions, key=lambda x: x['date'])

def analyze_table_headers(header_row):
    """Analyze table headers to map column types."""
    header_mapping = {
        'date_col': None,
        'debit_col': None,
        'credit_col': None,
        'balance_col': None,
        'reference_cols': []
    }
    
    if not header_row:
        return header_mapping
    
    for i, header in enumerate(header_row):
        if header is None:
            continue
            
        header_str = str(header).strip().upper()
        
        # Identify debit columns
        if any(keyword in header_str for keyword in ['DEBIT', 'DR', 'WITHDRAWAL', 'WITHDRAW']):
            header_mapping['debit_col'] = i
        
        # Identify credit columns  
        elif any(keyword in header_str for keyword in ['CREDIT', 'CR', 'DEPOSIT']):
            header_mapping['credit_col'] = i
            
        # Identify balance columns
        elif any(keyword in header_str for keyword in ['BALANCE', 'BAL', 'CLOSING']):
            header_mapping['balance_col'] = i
            
        # Identify date columns
        elif any(keyword in header_str for keyword in ['DATE', 'TXN DATE', 'TRANSACTION DATE']):
            header_mapping['date_col'] = i
            
        # Identify reference/ID columns to exclude
        elif any(keyword in header_str for keyword in ['REF', 'REFERENCE', 'CHEQUE', 'CHQUE', 'CHQ', 'INSTRUMENT', 'UTR', 'TXN ID', 'SERIAL', 'NO.']):
            header_mapping['reference_cols'].append(i)
    
    return header_mapping

def parse_transaction_row_with_headers(row, header_mapping):
    """Parse a table row using header mapping for accurate column identification."""
    try:
        # Try to find date - prioritize mapped date column, then first column
        date_col = header_mapping.get('date_col', 0)
        date_str = str(row[date_col]).strip() if date_col < len(row) and row[date_col] else ""
        
        # If mapped date column doesn't work, try first column
        if not date_str or not parse_date_string(date_str):
            date_str = str(row[0]).strip() if row[0] else ""
            
        parsed_date = parse_date_string(date_str)
        if not parsed_date:
            return None
        
        # Look for debit and credit amounts in mapped columns
        debit_amount = None
        credit_amount = None
        
        # Extract debit amount
        debit_col = header_mapping.get('debit_col')
        if debit_col is not None and debit_col < len(row) and row[debit_col]:
            debit_str = str(row[debit_col]).strip()
            debit_amount = parse_balance_string(debit_str)
            
        # Extract credit amount
        credit_col = header_mapping.get('credit_col')
        if credit_col is not None and credit_col < len(row) and row[credit_col]:
            credit_str = str(row[credit_col]).strip()
            credit_amount = parse_balance_string(credit_str)
        
        # Return data if we have either debit or credit amount
        if (debit_amount is not None and debit_amount > 0) or (credit_amount is not None and credit_amount > 0):
            return {
                'date': parsed_date,
                'balance': debit_amount if debit_amount and debit_amount > 0 else 0,
                'credit_amount': credit_amount if credit_amount and credit_amount > 0 else 0,
                'description': ' '.join([str(cell) for i, cell in enumerate(row[1:-1]) if cell and i+1 not in header_mapping.get('reference_cols', [])])
            }
        
        return None
    
    except Exception:
        return None

def parse_transaction_row(row):
    """Parse a table row to extract transaction data."""
    try:
        # Try to find date in first column
        date_str = str(row[0]).strip() if row[0] else ""
        parsed_date = parse_date_string(date_str)
        if not parsed_date:
            return None
        
        # Look for debit and credit columns
        balance = None
        credit_amount = None
        
        # Check each column for debit indicators
        for i, cell in enumerate(row):
            if cell is None:
                continue
            cell_str = str(cell).strip().upper()
            
            # Look for debit indicators
            if any(indicator in cell_str for indicator in ['DEBIT', 'DR', 'WITHDRAWAL', 'OUT', 'WITHDRAW']):
                balance_str = str(cell).strip()
                balance = parse_balance_string(balance_str)
                if balance is not None:
                    break
        
        # Check each column for credit indicators
        for i, cell in enumerate(row):
            if cell is None:
                continue
            cell_str = str(cell).strip().upper()
            
            # Look for credit indicators
            if any(indicator in cell_str for indicator in ['CREDIT', 'CR', 'DEPOSIT']):
                credit_str = str(cell).strip()
                credit_amount = parse_balance_string(credit_str)
                if credit_amount is not None:
                    break
        
        # Return data if we have either debit or credit amount
        if balance is not None or credit_amount is not None:
            return {
                'date': parsed_date,
                'balance': balance or 0,
                'credit_amount': credit_amount or 0,
                'description': ' '.join([str(cell) for cell in row[1:-1] if cell])
            }
        
        return None
    
    except Exception:
        return None

def parse_transaction_line(line):
    """Parse a text line to extract transaction data."""
    try:
        # Look for date patterns and balance patterns in the same line
        date_patterns = [
            r'\d{1,2}/\d{1,2}/\d{4}',  # MM/DD/YYYY or DD/MM/YYYY
            r'\d{1,2}-\d{1,2}-\d{4}',  # MM-DD-YYYY or DD-MM-YYYY
            r'\d{4}-\d{1,2}-\d{1,2}',  # YYYY-MM-DD
            r'\d{1,2}\s+\w+\s+\d{4}',  # DD Month YYYY
        ]
        
        # Find date in line
        parsed_date = None
        for pattern in date_patterns:
            date_match = re.search(pattern, line)
            if date_match:
                parsed_date = parse_date_string(date_match.group())
                if parsed_date:
                    break
        
        if not parsed_date:
            return None
        
        # Define patterns for both debit and credit amounts
        debit_patterns = [
            r'[Dd]ebit[:\s]*[\₹\$]?[\d,]+\.\d{2}',     # Debit: 1,234.56
            r'[Dd][Rr][:\s]*[\₹\$]?[\d,]+\.\d{2}',     # DR: 1,234.56  
            r'[Ww]ithdrawal[:\s]*[\₹\$]?[\d,]+\.\d{2}', # Withdrawal: 1,234.56
            r'[\₹\$]?[\d,]+\.\d{2}[\s]*[Dd][Rr]',      # 1,234.56 DR (Debit)
            r'[\₹\$]?[\d,]+\.\d{2}[\s]*[Dd]ebit',      # 1,234.56 Debit
        ]
        
        credit_patterns = [
            r'[Cc]redit[:\s]*[\₹\$]?[\d,]+\.\d{2}',    # Credit: 1,234.56
            r'[Cc][Rr][:\s]*[\₹\$]?[\d,]+\.\d{2}',     # CR: 1,234.56  
            r'[Dd]eposit[:\s]*[\₹\$]?[\d,]+\.\d{2}',   # Deposit: 1,234.56
            r'[\₹\$]?[\d,]+\.\d{2}[\s]*[Cc][Rr]',      # 1,234.56 CR (Credit)
            r'[\₹\$]?[\d,]+\.\d{2}[\s]*[Cc]redit',     # 1,234.56 Credit
        ]
        
        # Try to find debit amount in line
        balance = None
        credit_amount = None
        
        for pattern in debit_patterns:
            balance_match = re.search(pattern, line)
            if balance_match:
                # Extract just the numeric part
                numeric_part = re.search(r'[\₹\$]?[\d,]+\.\d{2}', balance_match.group())
                if numeric_part:
                    balance = parse_balance_string(numeric_part.group())
                    if balance is not None:
                        break
        
        # Try to find credit amount in line
        for pattern in credit_patterns:
            credit_match = re.search(pattern, line)
            if credit_match:
                # Extract just the numeric part
                numeric_part = re.search(r'[\₹\$]?[\d,]+\.\d{2}', credit_match.group())
                if numeric_part:
                    credit_amount = parse_balance_string(numeric_part.group())
                    if credit_amount is not None:
                        break
        
        # Return data if we have either debit or credit amount
        if balance is not None or credit_amount is not None:
            return {
                'date': parsed_date,
                'balance': balance or 0,
                'credit_amount': credit_amount or 0,
                'description': line.strip()
            }
        
        return None
    
    except Exception:
        return None

def parse_date_string(date_str):
    """Parse various date formats into a datetime object."""
    date_formats = [
        '%m/%d/%Y', '%d/%m/%Y',  # MM/DD/YYYY, DD/MM/YYYY
        '%m-%d-%Y', '%d-%m-%Y',  # MM-DD-YYYY, DD-MM-YYYY
        '%Y-%m-%d',              # YYYY-MM-DD
        '%d %B %Y', '%d %b %Y',  # DD Month YYYY, DD Mon YYYY
    ]
    
    date_str = date_str.strip()
    
    for fmt in date_formats:
        try:
            return datetime.strptime(date_str, fmt).date()
        except ValueError:
            continue
    
    return None

def parse_balance_string(balance_str):
    """Parse balance string into a float value."""
    try:
        # Clean the string
        balance_str = balance_str.strip()
        
        # Check for credit/debit indicators
        is_negative = 'DR' in balance_str.upper() or balance_str.startswith('-')
        
        # Remove currency symbols and indicators
        clean_balance = re.sub(r'[\$,\s]|[CcDdRr]+', '', balance_str)
        clean_balance = clean_balance.replace('-', '')
        
        # Convert to float
        balance = float(clean_balance)
        
        return -balance if is_negative else balance
    
    except (ValueError, AttributeError):
        return None

def get_target_dates_for_month(year, month):
    """Get the target dates (1st, 5th, 10th, 15th, 20th, 25th) for a given month."""
    target_days = [1, 5, 10, 15, 20, 25]
    target_dates = []
    
    for day in target_days:
        try:
            target_date = datetime(year, month, day).date()
            target_dates.append((day, target_date))
        except ValueError:
            # Handle cases where the day doesn't exist in the month (e.g., Feb 30)
            continue
    
    return target_dates

def find_balance_for_date(transactions, target_date):
    """Find balance and credit amounts for a specific date or nearest earlier date.
    If no earlier date available in current month, use last date from previous month."""
    
    # First try to find transactions up to and including the target date
    eligible_transactions = [
        t for t in transactions if t['date'] <= target_date
    ]
    
    if not eligible_transactions:
        return None, None, None
    
    # Get the transaction closest to (but not after) the target date
    # If multiple transactions on same date, pick the last one
    closest_transaction = max(eligible_transactions, key=lambda x: (x['date'], transactions.index(x)))
    
    # Check if the closest transaction is in the same month as target date
    target_month = (target_date.year, target_date.month)
    closest_month = (closest_transaction['date'].year, closest_transaction['date'].month)
    
    # If closest transaction is in same month, use it
    if target_month == closest_month:
        return closest_transaction['balance'], closest_transaction.get('credit_amount', 0), closest_transaction['date']
    
    # If closest transaction is from earlier month, check if there are any transactions in target month
    current_month_transactions = [
        t for t in transactions 
        if t['date'].year == target_date.year and t['date'].month == target_date.month
    ]
    
    # If there are transactions in current month but none before target date,
    # still use the earlier month's latest transaction
    if current_month_transactions:
        # Check if any current month transaction is on or before target date
        current_month_eligible = [
            t for t in current_month_transactions if t['date'] <= target_date
        ]
        if current_month_eligible:
            # Use the closest one from current month, if multiple on same date pick last one
            current_closest = max(current_month_eligible, key=lambda x: (x['date'], transactions.index(x)))
            return current_closest['balance'], current_closest.get('credit_amount', 0), current_closest['date']
    
    # Use the transaction from previous month (already found in closest_transaction)
    return closest_transaction['balance'], closest_transaction.get('credit_amount', 0), closest_transaction['date']

def process_pdf_and_store_data(file_path):
    """Process the PDF file and store the extracted data in the database."""
    # Parse the PDF
    transactions = parse_pdf_content(file_path)
    
    if not transactions:
        return False, "No transaction data found in the PDF"
    
    # Group transactions by month/year
    monthly_data = {}
    for transaction in transactions:
        month_key = (transaction['date'].year, transaction['date'].month)
        if month_key not in monthly_data:
            monthly_data[month_key] = []
        monthly_data[month_key].append(transaction)
    
    # Process each month
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    records_added = 0
    
    try:
        for (year, month), month_transactions in monthly_data.items():
            target_dates = get_target_dates_for_month(year, month)
            
            for target_day, target_date in target_dates:
                balance, credit_amount, actual_date = find_balance_for_date(transactions, target_date)
                
                if balance is not None and actual_date is not None:
                    cursor.execute('''
                        INSERT INTO balance_records 
                        (month, year, date_checked, actual_date_used, balance, credit_amount)
                        VALUES (?, ?, ?, ?, ?, ?)
                    ''', (month, year, target_day, actual_date.isoformat(), balance, credit_amount or 0))
                    records_added += 1
        
        conn.commit()
        return True, f"Successfully processed {records_added} balance records"
    
    except Exception as e:
        conn.rollback()
        return False, f"Database error: {str(e)}"
    
    finally:
        conn.close()

def get_all_balance_records():
    """Retrieve all balance records from the database grouped by month/year."""
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT month, year, date_checked, actual_date_used, balance, credit_amount
        FROM balance_records
        ORDER BY year, month, date_checked
    ''')
    
    records = cursor.fetchall()
    conn.close()
    
    # Group records by month/year
    grouped_records = {}
    for record in records:
        month, year, date_checked, actual_date_used, balance, credit_amount = record
        month_key = f"{year}-{month:02d}"
        
        if month_key not in grouped_records:
            grouped_records[month_key] = {
                'month': month,
                'year': year,
                'balances': {}
            }
        
        grouped_records[month_key]['balances'][date_checked] = {
            'actual_date': actual_date_used,
            'balance': balance,
            'credit_amount': credit_amount or 0
        }
    
    return grouped_records

@app.route('/')
def index():
    """Main page with upload form."""
    return render_template('index.html')

@app.route('/upload', methods=['POST'])
def upload_file():
    """Handle PDF file upload and processing."""
    if 'file' not in request.files:
        flash('No file selected')
        return redirect(url_for('index'))
    
    file = request.files['file']
    
    if not file.filename or file.filename == '':
        flash('No file selected')
        return redirect(url_for('index'))
    
    if not file or not allowed_file(file.filename):
        flash('Invalid file type. Please upload a PDF file.')
        return redirect(url_for('index'))
    
    try:
        # Save file temporarily
        filename = secure_filename(file.filename)
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S_')
        unique_filename = timestamp + filename
        file_path = os.path.join(UPLOAD_FOLDER, unique_filename)
        file.save(file_path)
        
        # Process the PDF
        success, message = process_pdf_and_store_data(file_path)
        
        # Delete the uploaded file for security
        try:
            os.remove(file_path)
        except OSError:
            pass  # File deletion failed, but continue
        
        if success:
            flash(message, 'success')
        else:
            flash(f'Processing failed: {message}', 'error')
        
        return redirect(url_for('results'))
    
    except Exception as e:
        flash(f'An error occurred: {str(e)}', 'error')
        return redirect(url_for('index'))

@app.route('/results')
def results():
    """Display the results table."""
    balance_records = get_all_balance_records()
    return render_template('results.html', balance_records=balance_records)

@app.route('/clear_data', methods=['POST'])
def clear_data():
    """Clear all data from the database."""
    try:
        conn = sqlite3.connect(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute('DELETE FROM balance_records')
        conn.commit()
        conn.close()
        flash('All data cleared successfully', 'success')
    except Exception as e:
        flash(f'Error clearing data: {str(e)}', 'error')
    
    return redirect(url_for('results'))

if __name__ == '__main__':
    init_database()
    app.run(host='0.0.0.0', port=5000, debug=True)