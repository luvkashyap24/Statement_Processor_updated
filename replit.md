# Bank Statement PDF Processor

## Overview

A Flask-based web application that processes PDF bank statements to extract and store balance data for specific dates. The application allows users to upload PDF bank statements, parses the content to identify transactions and balances, and stores the extracted data in a SQLite database. The system is designed to help users track their account balances over time by automatically extracting this information from PDF documents.

## User Preferences

Preferred communication style: Simple, everyday language.

## System Architecture

### Frontend Architecture
- **Web Interface**: Bootstrap-based responsive design with HTML templates
- **Template Engine**: Flask's Jinja2 templating system for dynamic content rendering
- **User Interface Components**:
  - Drag-and-drop file upload area with visual feedback
  - Results display table with formatted balance data
  - Flash messaging system for user notifications
  - Responsive design for mobile and desktop compatibility

### Backend Architecture
- **Web Framework**: Flask application with lightweight routing and request handling
- **File Processing**: PDF parsing using pdfplumber library for text extraction
- **Data Processing**: Pandas for data manipulation and analysis
- **File Handling**: Secure file upload with filename sanitization and type validation
- **Session Management**: Flask's built-in session handling with configurable secret key

### Data Storage
- **Database**: SQLite for local data persistence
- **Schema Design**: 
  - `balance_records` table storing monthly balance data
  - Fields include month, year, date_checked, actual_date_used, balance, and timestamps
- **Data Access**: Direct SQL queries using sqlite3 module
- **File Storage**: Local filesystem storage for uploaded PDF files in designated upload folder

### Security Considerations
- **File Upload Security**: Restricted file types (PDF only) and secure filename handling
- **Session Security**: Configurable secret key with environment variable fallback
- **Input Validation**: File type checking and secure file operations

### Application Flow
1. **Upload Phase**: User uploads PDF bank statement through web interface
2. **Processing Phase**: PDF content extraction and transaction parsing
3. **Storage Phase**: Balance data extraction and database storage
4. **Display Phase**: Formatted results presentation with balance history

## External Dependencies

### Python Libraries
- **Flask**: Web application framework for routing and request handling
- **pdfplumber**: PDF text extraction and parsing capabilities
- **pandas**: Data manipulation and analysis for transaction processing
- **werkzeug**: Secure filename handling and utility functions

### Frontend Dependencies
- **Bootstrap 5.1.3**: CSS framework for responsive design and UI components
- **CDN Delivery**: External CSS and potentially JavaScript libraries served via CDN

### File System Dependencies
- **Upload Directory**: Local filesystem storage for uploaded PDF files
- **SQLite Database**: File-based database storage in application directory
- **Temporary Files**: System temporary directory usage for file processing

### Environment Configuration
- **Session Secret**: Environment variable for session security configuration
- **File Paths**: Configurable upload folder and database paths
- **Development Settings**: Fallback configurations for development environment