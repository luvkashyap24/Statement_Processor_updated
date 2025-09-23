import os
import sqlite3
import pdfplumber
import pandas as pd
from datetime import datetime, timedelta
from flask import Flask, request, render_template, redirect, url_for, flash, jsonify, session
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
    
    # Table for balance records (specific target dates)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS balance_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month INTEGER NOT NULL,
            year INTEGER NOT NULL,
            date_checked INTEGER NOT NULL,
            actual_date_used TEXT NOT NULL,
            balance REAL NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    # Check if credit_records table exists and has the old schema
    cursor.execute("PRAGMA table_info(credit_records)")
    columns = [row[1] for row in cursor.fetchall()]
    
    # If table exists with old schema (has date_checked column), recreate it
    if 'date_checked' in columns and 'transaction_date' not in columns:
        print("Migrating credit_records table to new schema...")
        cursor.execute('DROP TABLE credit_records')
    
    # Table for ALL credit records (every credit entry)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS credit_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_date TEXT NOT NULL,
            credit_amount REAL NOT NULL,
            description TEXT,
            month INTEGER NOT NULL,
            year INTEGER NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    
    conn.commit()
    conn.close()

def parse_pdf_content_with_positions(file_path, balance_position, credit_position, date_format="DD/MM/YYYY"):
    """Parse PDF content using user-specified column positions and date format (counting from right)."""
    balance_transactions = []
    credit_transactions = []
    
    try:
        with pdfplumber.open(file_path) as pdf:
            for page_num, page in enumerate(pdf.pages):
                text = page.extract_text()
                if not text:
                    continue
                
                # Extract tables if available
                tables = page.extract_tables()
                if tables:
                    for table in tables:
                        if len(table) > 0:  # Must have at least one row
                            # Process all rows - don't assume first row is header
                            for row in table:
                                if row and len(row) >= max(balance_position, credit_position):
                                    parsed_balance = parse_row_with_positions(row, balance_position, credit_position, 'balance', date_format)
                                    if parsed_balance:
                                        balance_transactions.append(parsed_balance)
                                    
                                    parsed_credit = parse_row_with_positions(row, balance_position, credit_position, 'credit', date_format)
                                    if parsed_credit:
                                        credit_transactions.append(parsed_credit)
    
    except Exception as e:
        print(f"Error parsing PDF: {str(e)}")
        return {'balance': [], 'credit': []}
    
    # Remove only truly identical duplicates and sort by date for both transaction types
    def remove_duplicates_and_sort(transactions):
        unique_transactions = []
        seen = set()
        for transaction in transactions:
            # Include description to distinguish between multiple transactions with same amount/date
            key = (
                transaction['date'], 
                transaction.get('balance', transaction.get('credit_amount', 0)),
                transaction.get('description', '')[:50]  # First 50 chars of description to distinguish
            )
            if key not in seen:
                seen.add(key)
                unique_transactions.append(transaction)
        return sorted(unique_transactions, key=lambda x: x['date'])
    
    return {
        'balance': remove_duplicates_and_sort(balance_transactions),
        'credit': remove_duplicates_and_sort(credit_transactions)
    }

def parse_row_with_positions(row, balance_position, credit_position, transaction_type, date_format="DD/MM/YYYY"):
    """Parse a table row using user-specified column positions and date format."""
    try:
        # Validate row has enough columns
        if not row or len(row) < max(balance_position, credit_position):
            return None
            
        # Try to find date in any column (not just first)
        parsed_date = None
        date_column_idx = None
        for i, cell in enumerate(row):
            if cell:
                date_str = str(cell).strip()
                parsed_date = parse_date_string(date_str, date_format)
                if parsed_date:
                    date_column_idx = i
                    break
        
        if not parsed_date:
            return None
        
        # Convert position from right to index from left
        # Position 1 (rightmost) = index -1, Position 2 = index -2, etc.
        balance_idx = len(row) - balance_position
        credit_idx = len(row) - credit_position
        
        # Validate indices are within bounds
        if balance_idx < 0 or credit_idx < 0:
            return None
        
        # Build description excluding date column and amount columns
        excluded_indices = {date_column_idx, balance_idx, credit_idx}
        description_parts = []
        for i, cell in enumerate(row):
            if i not in excluded_indices and cell and str(cell).strip():
                description_parts.append(str(cell).strip())
        description = ' '.join(description_parts)
        
        if transaction_type == 'balance':
            if 0 <= balance_idx < len(row) and row[balance_idx]:
                balance_str = str(row[balance_idx]).strip()
                balance = parse_balance_string(balance_str)
                if balance is not None:
                    return {
                        'date': parsed_date,
                        'balance': balance,
                        'description': description
                    }
        
        elif transaction_type == 'credit':
            if 0 <= credit_idx < len(row) and row[credit_idx]:
                credit_str = str(row[credit_idx]).strip()
                credit_amount = parse_balance_string(credit_str)
                if credit_amount is not None and credit_amount > 0:
                    return {
                        'date': parsed_date,
                        'credit_amount': credit_amount,
                        'description': description
                    }
    
    except Exception as e:
        print(f"Error parsing row: {str(e)}")
        return None
    
    return None

def parse_pdf_content(file_path):
    """Parse PDF content to extract both balance and credit transaction data."""
    balance_transactions = []
    credit_transactions = []
    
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
                            
                            # Process if we can identify balance or credit columns
                            if header_mapping.get('balance_col') is not None or header_mapping.get('credit_col') is not None:
                                for row in table[1:]:  # Skip header row
                                    if row and len(row) >= 2:
                                        # Parse balance transactions (for target dates)
                                        if header_mapping.get('balance_col') is not None:
                                            parsed_balance = parse_transaction_row_with_headers(row, header_mapping, 'balance')
                                            if parsed_balance:
                                                balance_transactions.append(parsed_balance)
                                        
                                        # Parse credit transactions
                                        if header_mapping.get('credit_col') is not None:
                                            parsed_credit = parse_transaction_row_with_headers(row, header_mapping, 'credit')
                                            if parsed_credit:
                                                credit_transactions.append(parsed_credit)
                            else:
                                # Fallback to old method only if no header mapping found
                                for row in table:
                                    if row and len(row) >= 3:  # Minimum columns expected
                                        parsed_row = parse_transaction_row(row)
                                        if parsed_row:
                                            balance_transactions.append(parsed_row)
                
                # Also try to parse from text lines as fallback
                lines = text.split('\n')
                for line in lines:
                    parsed_balance = parse_transaction_line(line, 'balance')
                    if parsed_balance:
                        balance_transactions.append(parsed_balance)
                    
                    parsed_credit = parse_transaction_line(line, 'credit')
                    if parsed_credit:
                        credit_transactions.append(parsed_credit)
    
    except Exception as e:
        print(f"Error parsing PDF: {str(e)}")
        return {'balance': [], 'credit': []}
    
    # Remove only truly identical duplicates and sort by date for both transaction types
    def remove_duplicates_and_sort(transactions):
        unique_transactions = []
        seen = set()
        for transaction in transactions:
            # Include description to distinguish between multiple transactions with same amount/date
            key = (
                transaction['date'], 
                transaction.get('balance', transaction.get('credit_amount', 0)),
                transaction.get('description', '')[:50]  # First 50 chars of description to distinguish
            )
            if key not in seen:
                seen.add(key)
                unique_transactions.append(transaction)
        return sorted(unique_transactions, key=lambda x: x['date'])
    
    return {
        'balance': remove_duplicates_and_sort(balance_transactions),
        'credit': remove_duplicates_and_sort(credit_transactions)
    }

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
    
    # Debug: Print actual headers found
    print(f"DEBUG: Found headers: {[str(h).strip() if h else 'None' for h in header_row]}")
    
    for i, header in enumerate(header_row):
        if header is None:
            continue
            
        header_str = str(header).strip().upper()
        print(f"DEBUG: Analyzing column {i}: '{header_str}'")
        
        # Identify date columns (check first to prioritize)
        if any(keyword in header_str for keyword in [
            'DATE', 'TXN DATE', 'TRANSACTION DATE', 'TXN_DATE', 'TRANS DATE',
            'VALUE DATE', 'POSTING DATE', 'DATE OF TRANSACTION', 'DATED'
        ]):
            header_mapping['date_col'] = i
            print(f"DEBUG: Identified DATE column at index {i}: '{header_str}'")
            
        # Identify balance columns with comprehensive keywords
        elif any(keyword in header_str for keyword in [
            'BALANCE', 'BAL', 'CLOSING', 'CLOSING BALANCE', 'RUNNING BALANCE',
            'AVAILABLE BALANCE', 'CURRENT BALANCE', 'OUTSTANDING BALANCE',
            'AMOUNT BALANCE', 'BALANCE AMOUNT', 'CLOSING BAL', 'CL BAL',
            'RUNNING BAL', 'CURR BAL', 'AVAIL BAL', 'END BALANCE'
        ]):
            header_mapping['balance_col'] = i
            print(f"DEBUG: Identified BALANCE column at index {i}: '{header_str}'")
            
        # Identify credit columns  
        elif any(keyword in header_str for keyword in [
            'CREDIT', 'CR', 'DEPOSIT', 'DEPOSITS', 'CREDITS',
            'CREDIT AMOUNT', 'CREDIT AMT', 'CR AMT', 'AMOUNT CREDIT',
            'INWARD', 'RECEIPTS', 'MONEY IN', 'FUND TRANSFER IN'
        ]):
            header_mapping['credit_col'] = i
            print(f"DEBUG: Identified CREDIT column at index {i}: '{header_str}'")
        
        # Identify debit columns (kept for reference but not used for balance extraction)
        elif any(keyword in header_str for keyword in [
            'DEBIT', 'DR', 'WITHDRAWAL', 'WITHDRAW', 'WITHDRAWALS',
            'DEBIT AMOUNT', 'DEBIT AMT', 'DR AMT', 'AMOUNT DEBIT',
            'OUTWARD', 'PAYMENTS', 'MONEY OUT', 'FUND TRANSFER OUT'
        ]):
            header_mapping['debit_col'] = i
            print(f"DEBUG: Identified DEBIT column at index {i}: '{header_str}'")
            
        # Identify reference/ID columns to exclude
        elif any(keyword in header_str for keyword in [
            'REF', 'REFERENCE', 'CHEQUE', 'CHQUE', 'CHQ', 'INSTRUMENT', 
            'UTR', 'TXN ID', 'SERIAL', 'NO.', 'REF NO', 'REFERENCE NO',
            'TRANSACTION ID', 'ID', 'SERIAL NO', 'SR NO', 'SLIP NO',
            'VOUCHER NO', 'RECEIPT NO', 'CHEQUE NO', 'CHECK NO'
        ]):
            header_mapping['reference_cols'].append(i)
            print(f"DEBUG: Identified REFERENCE column at index {i}: '{header_str}'")
    
    print(f"DEBUG: Final header mapping: {header_mapping}")
    return header_mapping

def parse_transaction_row_with_headers(row, header_mapping, transaction_type='balance'):
    """Parse a table row using header mapping for accurate column identification."""
    try:
        # Try to find date - safely handle mapped date column or fall back to first column
        date_col = header_mapping.get('date_col')
        date_str = ""
        
        # Try mapped date column if it exists and is valid
        if date_col is not None and 0 <= date_col < len(row) and row[date_col]:
            date_str = str(row[date_col]).strip()
        
        # If mapped date column doesn't work, try first column
        if (not date_str or not parse_date_string(date_str)) and len(row) > 0 and row[0]:
            date_str = str(row[0]).strip()
            
        parsed_date = parse_date_string(date_str)
        if not parsed_date:
            return None
        
        # Look for amount in the appropriate column based on transaction type
        amount = None
        if transaction_type == 'balance':
            balance_col = header_mapping.get('balance_col')
            if balance_col is not None and balance_col < len(row) and row[balance_col]:
                amount_str = str(row[balance_col]).strip()
                amount = parse_balance_string(amount_str)
        else:  # credit
            credit_col = header_mapping.get('credit_col')
            if credit_col is not None and credit_col < len(row) and row[credit_col]:
                amount_str = str(row[credit_col]).strip()
                amount = parse_balance_string(amount_str)
        
        if amount is None:
            return None
        
        # Return appropriate structure based on transaction type
        if transaction_type == 'balance':
            return {
                'date': parsed_date,
                'balance': amount,
                'description': ' '.join([str(cell) for i, cell in enumerate(row[1:-1]) if cell and i+1 not in header_mapping.get('reference_cols', [])])
            }
        else:  # credit
            return {
                'date': parsed_date,
                'credit_amount': amount,
                'description': ' '.join([str(cell) for i, cell in enumerate(row[1:-1]) if cell and i+1 not in header_mapping.get('reference_cols', [])])
            }
    
    except Exception:
        return None

def parse_transaction_row(row):
    """Parse a table row to extract transaction data - fallback method when headers not detected."""
    try:
        print(f"DEBUG: Parsing row (fallback): {[str(cell).strip() if cell else 'None' for cell in row[:5]]}")
        
        # Try to find date in first column
        date_str = str(row[0]).strip() if row[0] else ""
        parsed_date = parse_date_string(date_str)
        if not parsed_date:
            print(f"DEBUG: No valid date found in first column: '{date_str}'")
            return None
        
        # Look for balance column (prioritize balance over debit/credit)
        balance = None
        balance_str = ""
        
        # Check each column for balance indicators, prioritizing balance columns
        for i, cell in enumerate(row):
            if cell is None:
                continue
            cell_str = str(cell).strip().upper()
            
            # Look for balance indicators or balance amounts
            if any(indicator in cell_str for indicator in [
                'BALANCE', 'BAL', 'CLOSING', 'CLOSING BALANCE', 'RUNNING BALANCE',
                'AVAILABLE BALANCE', 'CURRENT BALANCE'
            ]):
                balance_str = str(cell).strip()
                balance = parse_balance_string(balance_str)
                print(f"DEBUG: Found balance indicator in column {i}: '{cell_str}' -> {balance}")
                if balance is not None:
                    break
        
        # If no explicit balance column found, look for numeric values intelligently
        if balance is None:
            print("DEBUG: No explicit balance column found, looking for numeric values")
            
            # Look for the pattern: typically balance is in second-to-last or third-to-last numeric column
            # Skip the very last column as it might be account number or other reference
            numeric_columns = []
            for i, cell in enumerate(row):
                if cell is None:
                    continue
                cell_str = str(cell).strip()
                potential_balance = parse_balance_string(cell_str)
                if potential_balance is not None:
                    numeric_columns.append((i, potential_balance, cell_str))
            
            print(f"DEBUG: Found numeric columns: {[(i, val, text) for i, val, text in numeric_columns]}")
            
            # If we have multiple numeric columns, prefer the one that looks like a running balance
            if len(numeric_columns) >= 2:
                # Skip the last numeric column and use the second-to-last (usually running balance)
                balance_col_idx, balance, balance_str = numeric_columns[-2]
                print(f"DEBUG: Using second-to-last numeric column {balance_col_idx} as balance: '{balance_str}' -> {balance}")
            elif len(numeric_columns) == 1:
                # If only one numeric column, use it
                balance_col_idx, balance, balance_str = numeric_columns[0]
                print(f"DEBUG: Using only numeric column {balance_col_idx} as balance: '{balance_str}' -> {balance}")
            else:
                print("DEBUG: No numeric columns found")
        
        if balance is None:
            print("DEBUG: No balance found in row")
            return None
        
        description = ' '.join([str(cell) for cell in row[1:-1] if cell and str(cell).strip()])
        print(f"DEBUG: Successfully parsed balance transaction: date={parsed_date}, balance={balance}")
        
        return {
            'date': parsed_date,
            'balance': balance,
            'description': description
        }
    
    except Exception as e:
        print(f"DEBUG: Error parsing transaction row: {str(e)}")
        return None

def parse_transaction_line(line, transaction_type='balance'):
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
        
        if transaction_type == 'balance':
            # Look for balance patterns
            balance_patterns = [
                r'[Bb]alance[:\s]*[\₹\$]?[\d,]+\.?\d*',     # Balance: 1,234.56
                r'[Bb][Aa][Ll][:\s]*[\₹\$]?[\d,]+\.?\d*',   # BAL: 1,234.56  
                r'[Cc]losing[:\s]*[\₹\$]?[\d,]+\.?\d*',     # Closing: 1,234.56
                r'[\₹\$]?[\d,]+\.?\d*[\s]*[Bb]al',          # 1,234.56 Bal
                r'[\₹\$]?[\d,]+\.?\d*[\s]*[Bb]alance',      # 1,234.56 Balance
            ]
            
            # Find balance amount in line
            amount = None
            for pattern in balance_patterns:
                amount_match = re.search(pattern, line)
                if amount_match:
                    # Extract just the numeric part
                    numeric_part = re.search(r'[\₹\$]?[\d,]+\.?\d*', amount_match.group())
                    if numeric_part:
                        amount = parse_balance_string(numeric_part.group())
                        if amount is not None:
                            break
            
            # If no explicit balance pattern found, look for any numeric value at end of line
            if amount is None:
                # Look for numeric values that could be balance
                numeric_match = re.search(r'[\₹\$]?[\d,]+\.?\d*$', line.strip())
                if numeric_match:
                    amount = parse_balance_string(numeric_match.group())
            
            if amount is None:
                return None
            
            return {
                'date': parsed_date,
                'balance': amount,
                'description': line.strip()
            }
        
        else:  # credit
            # Prioritize credit patterns
            credit_patterns = [
                r'[Cc]redit[:\s]*[\₹\$]?[\d,]+\.\d{2}',     # Credit: 1,234.56
                r'[Cc][Rr][:\s]*[\₹\$]?[\d,]+\.\d{2}',      # CR: 1,234.56  
                r'[Dd]eposit[:\s]*[\₹\$]?[\d,]+\.\d{2}',    # Deposit: 1,234.56
                r'[\₹\$]?[\d,]+\.\d{2}[\s]*[Cc][Rr]',       # 1,234.56 CR (Credit)
                r'[\₹\$]?[\d,]+\.\d{2}[\s]*[Cc]redit',      # 1,234.56 Credit
            ]
            
            # Skip lines that clearly indicate balance/debit without credit context
            if re.search(r'[Bb]alance[:\s]*[\₹\$]?[\d,]+\.\d{2}', line) and 'CREDIT' not in line.upper():
                return None
            if re.search(r'[Dd]ebit[:\s]*[\₹\$]?[\d,]+\.\d{2}', line) and 'CREDIT' not in line.upper():
                return None
            
            # Find credit amount in line
            amount = None
            for pattern in credit_patterns:
                amount_match = re.search(pattern, line)
                if amount_match:
                    # Extract just the numeric part
                    numeric_part = re.search(r'[\₹\$]?[\d,]+\.\d{2}', amount_match.group())
                    if numeric_part:
                        amount = parse_balance_string(numeric_part.group())
                        if amount is not None:
                            break
            
            if amount is None:
                return None
                
            return {
                'date': parsed_date,
                'credit_amount': amount,
                'description': line.strip()
            }
    
    except Exception:
        return None

def parse_date_string(date_str, date_format="DD/MM/YYYY"):
    """Parse date string using the specified format."""
    date_str = date_str.strip()
    
    # Map user-friendly format names to Python format strings
    format_mapping = {
        'DD/MM/YYYY': '%d/%m/%Y',
        'MM/DD/YYYY': '%m/%d/%Y',
        'DD-MM-YYYY': '%d-%m-%Y',
        'MM-DD-YYYY': '%m-%d-%Y',
        'YYYY-MM-DD': '%Y-%m-%d'
    }
    
    # First try unambiguous formats that don't depend on day/month position
    unambiguous_formats = [
        '%Y-%m-%d',              # YYYY-MM-DD
        '%d %B %Y', '%d %b %Y',  # DD Month YYYY, DD Mon YYYY
        '%B %d, %Y', '%b %d, %Y', # Month DD, YYYY
    ]
    
    for fmt in unambiguous_formats:
        try:
            return datetime.strptime(date_str, fmt).date()
        except ValueError:
            continue
    
    # Use the user-specified format
    python_format = format_mapping.get(date_format, '%d/%m/%Y')
    
    try:
        return datetime.strptime(date_str, python_format).date()
    except ValueError:
        pass
    
    # If the exact format fails, try the alternate separator
    if date_format in ['DD/MM/YYYY', 'MM/DD/YYYY']:
        # Try with dash separator
        alternate_format = python_format.replace('/', '-')
        try:
            return datetime.strptime(date_str, alternate_format).date()
        except ValueError:
            pass
    elif date_format in ['DD-MM-YYYY', 'MM-DD-YYYY']:
        # Try with slash separator
        alternate_format = python_format.replace('-', '/')
        try:
            return datetime.strptime(date_str, alternate_format).date()
        except ValueError:
            pass
    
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
    """Find balance for a specific date or nearest earlier date.
    If no earlier date available in current month, use last date from previous month."""
    
    # First try to find transactions up to and including the target date
    eligible_transactions = [
        t for t in transactions if t['date'] <= target_date
    ]
    
    if not eligible_transactions:
        return None, None
    
    # Get the transaction closest to (but not after) the target date
    # If multiple transactions on same date, pick the last one
    closest_transaction = max(eligible_transactions, key=lambda x: (x['date'], transactions.index(x)))
    
    # Check if the closest transaction is in the same month as target date
    target_month = (target_date.year, target_date.month)
    closest_month = (closest_transaction['date'].year, closest_transaction['date'].month)
    
    # If closest transaction is in same month, use it
    if target_month == closest_month:
        return closest_transaction['balance'], closest_transaction['date']
    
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
            return current_closest['balance'], current_closest['date']
    
    # Use the transaction from previous month (already found in closest_transaction)
    return closest_transaction['balance'], closest_transaction['date']

def find_credit_for_date(transactions, target_date):
    """Find the credit amount for a specific target date using cross-month lookup logic."""
    # If no transactions, return None
    if not transactions:
        return None, None
    
    # Filter transactions up to and including target date
    eligible_transactions = [t for t in transactions if t['date'] <= target_date]
    
    if not eligible_transactions:
        return None, None
    
    # Find closest transaction on or before target date
    closest_transaction = max(eligible_transactions, key=lambda x: x['date'])
    
    # If multiple transactions on the same date, pick the last one in the list
    same_date_transactions = [
        t for t in transactions 
        if t['date'] == closest_transaction['date']
    ]
    if len(same_date_transactions) > 1:
        # Pick the last occurrence in the original list
        last_index = -1
        last_transaction = None
        for i, transaction in enumerate(transactions):
            if transaction['date'] == closest_transaction['date']:
                if i > last_index:
                    last_index = i
                    last_transaction = transaction
        if last_transaction:
            closest_transaction = last_transaction
    
    # Get transactions from the same month as target date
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
            if current_closest and 'credit_amount' in current_closest:
                return current_closest['credit_amount'], current_closest['date']
    
    # Use the transaction from previous month (already found in closest_transaction)
    if closest_transaction and 'credit_amount' in closest_transaction:
        return closest_transaction['credit_amount'], closest_transaction['date']
    else:
        return None, None

def process_pdf_with_columns(file_path, balance_position, credit_position, date_format):
    """Process PDF with user-specified column positions and date format (counting from right)."""
    # Parse the PDF with column positions and date format
    parsed_data = parse_pdf_content_with_positions(file_path, balance_position, credit_position, date_format)
    
    if not parsed_data or (not parsed_data.get('balance') and not parsed_data.get('credit')):
        return False, "No transaction data found in the PDF"
    
    balance_transactions = parsed_data.get('balance', [])
    credit_transactions = parsed_data.get('credit', [])
    
    # Group balance transactions by month/year
    balance_monthly_data = {}
    for transaction in balance_transactions:
        month_key = (transaction['date'].year, transaction['date'].month)
        if month_key not in balance_monthly_data:
            balance_monthly_data[month_key] = []
        balance_monthly_data[month_key].append(transaction)
    
    # Group credit transactions by month/year
    credit_monthly_data = {}
    for transaction in credit_transactions:
        month_key = (transaction['date'].year, transaction['date'].month)
        if month_key not in credit_monthly_data:
            credit_monthly_data[month_key] = []
        credit_monthly_data[month_key].append(transaction)
    
    # Process each month for both balance and credit data
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    balance_records_added = 0
    credit_records_added = 0
    
    try:
        # Process balance transactions
        for (year, month), month_transactions in balance_monthly_data.items():
            target_dates = get_target_dates_for_month(year, month)
            
            for target_day, target_date in target_dates:
                balance, actual_date = find_balance_for_date(balance_transactions, target_date)
                
                if balance is not None and actual_date is not None:
                    cursor.execute('''
                        INSERT INTO balance_records 
                        (month, year, date_checked, actual_date_used, balance)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (month, year, target_day, actual_date.isoformat(), balance))
                    balance_records_added += 1
        
        # Process ALL credit transactions (not just target dates)
        # First, check existing records to prevent duplicates
        for transaction in credit_transactions:
            if transaction.get('credit_amount') and transaction['credit_amount'] > 0:
                # Check if this exact transaction already exists
                cursor.execute('''
                    SELECT COUNT(*) FROM credit_records 
                    WHERE transaction_date = ? AND credit_amount = ? AND description = ?
                ''', (
                    transaction['date'].isoformat(),
                    transaction['credit_amount'],
                    transaction.get('description', '')
                ))
                
                exists = cursor.fetchone()[0] > 0
                
                if not exists:
                    cursor.execute('''
                        INSERT INTO credit_records 
                        (transaction_date, credit_amount, description, month, year)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (
                        transaction['date'].isoformat(),
                        transaction['credit_amount'],
                        transaction.get('description', ''),
                        transaction['date'].month,
                        transaction['date'].year
                    ))
                    credit_records_added += 1
        
        conn.commit()
        return True, f"Successfully processed {balance_records_added} balance records and {credit_records_added} credit records"
    
    except Exception as e:
        conn.rollback()
        return False, f"Database error: {str(e)}"
    finally:
        conn.close()

def process_pdf_and_store_data(file_path):
    """Process the PDF file and store both balance and credit data in the database."""
    # Parse the PDF
    parsed_data = parse_pdf_content(file_path)
    
    if not parsed_data or (not parsed_data.get('balance') and not parsed_data.get('credit')):
        return False, "No transaction data found in the PDF"
    
    balance_transactions = parsed_data.get('balance', [])
    credit_transactions = parsed_data.get('credit', [])
    
    # Group balance transactions by month/year
    balance_monthly_data = {}
    for transaction in balance_transactions:
        month_key = (transaction['date'].year, transaction['date'].month)
        if month_key not in balance_monthly_data:
            balance_monthly_data[month_key] = []
        balance_monthly_data[month_key].append(transaction)
    
    # Group credit transactions by month/year
    credit_monthly_data = {}
    for transaction in credit_transactions:
        month_key = (transaction['date'].year, transaction['date'].month)
        if month_key not in credit_monthly_data:
            credit_monthly_data[month_key] = []
        credit_monthly_data[month_key].append(transaction)
    
    # Process each month for both balance and credit data
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    balance_records_added = 0
    credit_records_added = 0
    
    try:
        # Process balance transactions
        for (year, month), month_transactions in balance_monthly_data.items():
            target_dates = get_target_dates_for_month(year, month)
            
            for target_day, target_date in target_dates:
                balance, actual_date = find_balance_for_date(balance_transactions, target_date)
                
                if balance is not None and actual_date is not None:
                    cursor.execute('''
                        INSERT INTO balance_records 
                        (month, year, date_checked, actual_date_used, balance)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (month, year, target_day, actual_date.isoformat(), balance))
                    balance_records_added += 1
        
        # Process ALL credit transactions (not just target dates)
        # First, check existing records to prevent duplicates
        for transaction in credit_transactions:
            if transaction.get('credit_amount') and transaction['credit_amount'] > 0:
                # Check if this exact transaction already exists
                cursor.execute('''
                    SELECT COUNT(*) FROM credit_records 
                    WHERE transaction_date = ? AND credit_amount = ? AND description = ?
                ''', (
                    transaction['date'].isoformat(),
                    transaction['credit_amount'],
                    transaction.get('description', '')
                ))
                
                exists = cursor.fetchone()[0] > 0
                
                if not exists:
                    cursor.execute('''
                        INSERT INTO credit_records 
                        (transaction_date, credit_amount, description, month, year)
                        VALUES (?, ?, ?, ?, ?)
                    ''', (
                        transaction['date'].isoformat(),
                        transaction['credit_amount'],
                        transaction.get('description', ''),
                        transaction['date'].month,
                        transaction['date'].year
                    ))
                    credit_records_added += 1
        
        conn.commit()
        return True, f"Successfully processed {balance_records_added} balance records and {credit_records_added} credit records"
    
    except Exception as e:
        conn.rollback()
        return False, f"Database error: {str(e)}"
    
    finally:
        conn.close()

def get_pdf_sample_data(file_path):
    """Extract sample data from PDF to show table structure to user."""
    try:
        with pdfplumber.open(file_path) as pdf:
            for page_num, page in enumerate(pdf.pages):
                tables = page.extract_tables()
                if tables:
                    for table in tables:
                        if len(table) > 0:  # Must have at least one row
                            # Get first few rows as sample
                            sample_rows = table[:5]  # Show first 5 rows
                            return {
                                'headers': table[0] if table[0] else [],
                                'sample_rows': sample_rows,
                                'total_columns': len(table[0]) if table[0] else 0
                            }
    except Exception as e:
        print(f"Error extracting sample data: {str(e)}")
        return None
    
    return None

def get_all_credit_records():
    """Retrieve ALL credit records from the database grouped by month/year."""
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    try:
        cursor.execute('''
            SELECT transaction_date, credit_amount, description, month, year, created_at
            FROM credit_records
            ORDER BY year DESC, month DESC, transaction_date DESC
        ''')
        rows = cursor.fetchall()
        
        # Group by month/year
        grouped_data = {}
        total_credits = 0
        
        for row in rows:
            transaction_date, credit_amount, description, month, year, created_at = row
            
            # Parse the transaction date
            try:
                if 'T' in transaction_date:
                    trans_date = datetime.fromisoformat(transaction_date.replace('Z', '+00:00'))
                else:
                    trans_date = datetime.fromisoformat(transaction_date)
            except:
                # Fallback: try to parse as date string
                trans_date = parse_date_string(transaction_date)
                if not trans_date:
                    trans_date = None
            
            month_key = f"{year}-{month:02d}"
            month_name = datetime(year, month, 1).strftime('%B %Y')
            
            if month_key not in grouped_data:
                grouped_data[month_key] = {
                    'month_name': month_name,
                    'year': year,
                    'month': month,
                    'credits': [],
                    'total': 0
                }
            
            credit_info = {
                'date': trans_date,
                'credit_amount': credit_amount,
                'description': description or f"Credit transaction"
            }
            
            # Add to the month's credit list
            grouped_data[month_key]['credits'].append(credit_info)
            grouped_data[month_key]['total'] += credit_amount
            total_credits += credit_amount
        
        return grouped_data, total_credits
        
    finally:
        conn.close()

def get_all_balance_records():
    """Retrieve all balance records from the database grouped by month/year."""
    conn = sqlite3.connect(DATABASE_PATH)
    cursor = conn.cursor()
    
    cursor.execute('''
        SELECT month, year, date_checked, actual_date_used, balance
        FROM balance_records
        ORDER BY year, month, date_checked
    ''')
    
    records = cursor.fetchall()
    conn.close()
    
    # Group records by month/year
    grouped_records = {}
    for record in records:
        month, year, date_checked, actual_date_used, balance = record
        month_key = f"{year}-{month:02d}"
        
        if month_key not in grouped_records:
            grouped_records[month_key] = {
                'month': month,
                'year': year,
                'balances': {}
            }
        
        grouped_records[month_key]['balances'][date_checked] = {
            'actual_date': actual_date_used,
            'balance': balance
        }
    
    return grouped_records

@app.route('/')
def index():
    """Main page with upload form. Automatically clears previous data."""
    # Automatically clear all previous data when accessing home page
    try:
        conn = sqlite3.connect(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute('DELETE FROM balance_records')
        cursor.execute('DELETE FROM credit_records')
        conn.commit()
        conn.close()
        print("Previous data automatically cleared")
    except Exception as e:
        print(f"Error clearing data: {str(e)}")
    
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
        
        # Store file path in session for later processing
        session['pdf_file_path'] = file_path
        session['pdf_filename'] = unique_filename
        
        # Get sample data from PDF to show user the table structure
        sample_data = get_pdf_sample_data(file_path)
        
        if sample_data:
            return render_template('column_selection.html', 
                                 sample_data=sample_data,
                                 filename=filename)
        else:
            flash('Could not read PDF table structure. Please check your PDF format.', 'error')
            # Clean up file
            try:
                os.remove(file_path)
            except OSError:
                pass
            return redirect(url_for('index'))
    
    except Exception as e:
        flash(f'An error occurred: {str(e)}', 'error')
        return redirect(url_for('index'))

@app.route('/favicon.ico')
def favicon():
    return '', 204

@app.route('/process_columns', methods=['POST'])
def process_columns():
    """Process PDF with user-specified column positions."""
    if 'pdf_file_path' not in session:
        flash('No PDF file found. Please upload again.', 'error')
        return redirect(url_for('index'))
    
    try:
        # Get column positions and date format from form
        balance_position = request.form.get('balance_position', type=int)
        credit_position = request.form.get('credit_position', type=int)
        date_format = request.form.get('date_format')
        
        # Validate column positions and date format
        if not balance_position or not credit_position or not date_format:
            flash('Please specify Balance column, Credit column positions, and Date format.', 'error')
            return redirect(url_for('index'))
            
        if balance_position < 1 or credit_position < 1:
            flash('Column positions must be 1 or greater.', 'error')
            return redirect(url_for('index'))
            
        if balance_position == credit_position:
            flash('Balance and Credit columns cannot be the same position.', 'error')
            return redirect(url_for('index'))
        
        file_path = session['pdf_file_path']
        
        # Process the PDF with specified column positions and date format
        success, message = process_pdf_with_columns(file_path, balance_position, credit_position, date_format)
        
        # Clean up uploaded file
        try:
            os.remove(file_path)
        except OSError:
            pass
        
        # Clear session data
        session.pop('pdf_file_path', None)
        session.pop('pdf_filename', None)
        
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
    """Display the results tables for both balance and credit data."""
    balance_records = get_all_balance_records()
    credit_records, total_credits = get_all_credit_records()
    return render_template('results.html', balance_records=balance_records, credit_records=credit_records, total_credits=total_credits)

@app.route('/clear_data', methods=['POST'])
def clear_data():
    """Clear all balance and credit data from the database."""
    try:
        conn = sqlite3.connect(DATABASE_PATH)
        cursor = conn.cursor()
        cursor.execute('DELETE FROM balance_records')
        cursor.execute('DELETE FROM credit_records')
        conn.commit()
        conn.close()
        flash('All balance and credit data cleared successfully', 'success')
    except Exception as e:
        flash(f'Error clearing data: {str(e)}', 'error')
    
    return redirect(url_for('results'))

if __name__ == '__main__':
    print("\n" + "="*50)
    print("🚀 Bank Statement PDF Processor")
    print("Created by Lokesh")
    print("="*50 + "\n")
    init_database()
    app.run(host='0.0.0.0', port=5000, debug=True)