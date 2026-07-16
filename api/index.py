from flask import Flask, request, jsonify, session
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, logout_user, login_required, current_user
from werkzeug.security import generate_password_hash, check_password_hash
from flask_cors import CORS
import os
from datetime import datetime, timedelta

app = Flask(__name__)
app.config['SECRET_KEY'] = os.urandom(24)

# Database configuration for Vercel and Local
# Use Postgres if available (Vercel), otherwise fallback to local SQLite
database_url = os.environ.get('POSTGRES_URL') or os.environ.get('DATABASE_URL')

if database_url:
    # SQLAlchemy requires 'postgresql://' instead of 'postgres://'
    if database_url.startswith("postgres://"):
        database_url = database_url.replace("postgres://", "postgresql://", 1)
    app.config['SQLALCHEMY_DATABASE_URI'] = database_url
else:
    # Use the system temp directory to store the database locally
    import tempfile
    data_dir = os.path.join(tempfile.gettempdir(), "asap_crisis_network")
    if not os.path.exists(data_dir):
        os.makedirs(data_dir)

    db_path = os.path.join(data_dir, "asap.db")
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{db_path}'

app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)
login_manager = LoginManager()
login_manager.init_app(app)

# Ensure database tables are created on startup (important for Vercel/Stateless environments)
with app.app_context():
    db.create_all()

# Remove Flask-CORS initialization to handle it manually and avoid conflicts

@app.after_request
def add_cors_headers(response):
    origin = request.headers.get('Origin')
    if origin:
        response.headers['Access-Control-Allow-Origin'] = origin
        response.headers['Access-Control-Allow-Credentials'] = 'true'
        response.headers['Access-Control-Allow-Headers'] = 'Content-Type, Authorization, X-Requested-With'
        response.headers['Access-Control-Allow-Methods'] = 'GET, POST, PUT, DELETE, OPTIONS, PATCH'
    
    # Handle preflight (OPTIONS) requests directly
    if request.method == 'OPTIONS':
        response.status_code = 204
    return response

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(120), nullable=False)
    full_name = db.Column(db.String(100), nullable=False)
    role = db.Column(db.String(20), default='civilian') # civilian, volunteer
    credential = db.Column(db.String(50), default='none') # none, cpr, emt, paramedic, search
    lat = db.Column(db.Float, nullable=True)
    lng = db.Column(db.Float, nullable=True)
    last_active = db.Column(db.DateTime, default=datetime.utcnow)

@app.route('/api/location', methods=['POST'])
@login_required
def update_location():
    data = request.json
    new_lat = data.get('lat')
    new_lng = data.get('lng')
    
    # Check if location has actually changed significantly to reduce DB writes
    # This helps prevent Live Server from reloading the page too often
    location_changed = (
        current_user.lat is None or 
        abs((current_user.lat or 0) - new_lat) > 0.0001 or 
        abs((current_user.lng or 0) - new_lng) > 0.0001
    )
    
    # Also update if last_active is more than 30 seconds old
    time_since_active = datetime.utcnow() - (current_user.last_active or datetime.min)
    needs_heartbeat = time_since_active > timedelta(seconds=30)
    
    message = 'Location unchanged (skipped write)'
    if location_changed or needs_heartbeat:
        current_user.lat = new_lat
        current_user.lng = new_lng
        current_user.last_active = datetime.utcnow()
        db.session.commit()
        message = 'Location updated (persistent)'
    
    # Check for active mission for this responder
    active_mission_resp = EmergencyResponse.query.filter_by(responder_id=current_user.id).filter(EmergencyResponse.status.in_(['responding', 'arrived'])).first()
    mission_data = None
    if active_mission_resp:
        emergency = Emergency.query.get(active_mission_resp.emergency_id)
        if emergency and emergency.status == 'active':
            reporter = User.query.get(emergency.user_id)
            mission_data = {
                'emergency_id': emergency.id,
                'lat': emergency.lat,
                'lng': emergency.lng,
                'extra_info': emergency.extra_info,
                'reporter_name': reporter.full_name if reporter else 'Unknown',
                'status': active_mission_resp.status
            }
            
    return jsonify({
        'message': message,
        'active_mission': mission_data
    }), 200

@app.route('/api/users/active', methods=['GET'])
def get_active_users():
    try:
        # Show users active in the last 5 minutes
        time_threshold = datetime.utcnow() - timedelta(minutes=5)
        
        # Filter users who have coordinates and were active recently
        users = User.query.filter(
            User.lat.isnot(None), 
            User.lng.isnot(None)
        ).all()
        
        # Filter in Python to avoid potential SQLite datetime comparison issues
        active_list = []
        for u in users:
            try:
                # Handle potential None values for last_active
                if u.last_active:
                    # If u.last_active is a string (can happen in some SQLite/SQLAlchemy configs),
                    # convert it to datetime
                    val = u.last_active
                    if isinstance(val, str):
                        # Attempt to parse common SQLite date strings
                        try:
                            val = datetime.strptime(val.split('.')[0], '%Y-%m-%d %H:%M:%S')
                        except:
                            continue
                    
                    if val >= time_threshold:
                        active_list.append({
                            'id': u.id,
                            'username': u.username,
                            'full_name': u.full_name,
                            'role': u.role,
                            'credential': u.credential,
                            'lat': u.lat,
                            'lng': u.lng
                        })
            except Exception as e:
                print(f"Error processing user {u.id}: {e}")
                continue
        
        return jsonify({'users': active_list}), 200
    except Exception as e:
        import traceback
        error_msg = traceback.format_exc()
        print(f"Error fetching users:\n{error_msg}")
        return jsonify({'message': 'Internal Server Error', 'error': str(e)}), 500

class Emergency(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'))
    lat = db.Column(db.Float)
    lng = db.Column(db.Float)
    extra_info = db.Column(db.Text)
    status = db.Column(db.String(20), default='active') # active, resolved
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class EmergencyResponse(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    emergency_id = db.Column(db.Integer, db.ForeignKey('emergency.id'), nullable=False)
    responder_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    status = db.Column(db.String(20), default='responding') # responding, arrived, completed
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

@app.route('/api/emergency', methods=['POST'])
@login_required
def report_emergency():
    data = request.json
    
    # Resolve any existing active emergencies for this user to prevent clutter
    Emergency.query.filter_by(user_id=current_user.id, status='active').update({'status': 'resolved'})
    
    new_emergency = Emergency(
        user_id=current_user.id,
        lat=data.get('lat'),
        lng=data.get('lng'),
        extra_info=data.get('extra_info', ''),
        created_at=datetime.utcnow()
    )
    db.session.add(new_emergency)
    
    # Update user active status
    current_user.last_active = datetime.utcnow()
    
    db.session.commit()
    return jsonify({'message': 'Emergency reported', 'id': new_emergency.id}), 201

@app.route('/api/emergency/<int:id>/resolve', methods=['POST'])
@login_required
def resolve_emergency(id):
    emergency = Emergency.query.get(id)
    if not emergency or emergency.user_id != current_user.id:
        return jsonify({'message': 'Unauthorized'}), 403
    
    emergency.status = 'resolved'
    # IMPORTANT: Mark all responses to this emergency as 'completed' so helpers know it's over
    EmergencyResponse.query.filter_by(emergency_id=id).update({'status': 'completed'})
    db.session.commit()
    return jsonify({'message': 'Emergency resolved'}), 200

@app.route('/api/emergency/<int:id>/respond', methods=['POST'])
@login_required
def respond_to_emergency(id):
    emergency = Emergency.query.get(id)
    if not emergency or emergency.status != 'active':
        return jsonify({'message': 'Emergency is no longer active'}), 404
    
    # Check if user is already responding
    existing = EmergencyResponse.query.filter_by(emergency_id=id, responder_id=current_user.id).first()
    if existing:
        return jsonify({'message': 'Already responding to this emergency'}), 200
    
    new_response = EmergencyResponse(
        emergency_id=id,
        responder_id=current_user.id,
        status='responding'
    )
    db.session.add(new_response)
    db.session.commit()
    return jsonify({'message': 'Response registered'}), 201

@app.route('/api/emergency/<int:id>/responders', methods=['GET'])
def get_emergency_responders(id):
    responses = EmergencyResponse.query.filter_by(emergency_id=id).all()
    responders = []
    for r in responses:
        user = User.query.get(r.responder_id)
        if user:
            responders.append({
                'id': user.id,
                'full_name': user.full_name,
                'role': user.role,
                'credential': user.credential,
                'lat': user.lat,
                'lng': user.lng,
                'status': r.status
            })
    return jsonify({'responders': responders}), 200

@app.route('/api/emergency/<int:id>/status', methods=['PATCH'])
@login_required
def update_response_status(id):
    data = request.json
    new_status = data.get('status') # arrived, completed
    
    response = EmergencyResponse.query.filter_by(emergency_id=id, responder_id=current_user.id).first()
    if not response:
        return jsonify({'message': 'No active response found'}), 404
    
    response.status = new_status
    
    # If the mission is completed, also resolve the main emergency
    if new_status == 'completed':
        emergency = Emergency.query.get(id)
        if emergency:
            emergency.status = 'resolved'
            # Mark all other responses to this emergency as completed too
            EmergencyResponse.query.filter_by(emergency_id=id).update({'status': 'completed'})
            
    db.session.commit()
    return jsonify({'message': f'Status updated to {new_status}'}), 200

@app.route('/api/emergencies/active', methods=['GET'])
def get_active_emergencies():
    # Only show emergencies from the last 30 minutes
    time_threshold = datetime.utcnow() - timedelta(minutes=30)
    
    emergencies = Emergency.query.filter(
        Emergency.status == 'active',
        Emergency.created_at >= time_threshold
    ).all()
    
    active_emergencies = []
    for e in emergencies:
        user = User.query.get(e.user_id)
        # Only show if user was active in the last 10 minutes
        user_active_threshold = datetime.utcnow() - timedelta(minutes=10)
        
        if user and user.last_active and user.last_active >= user_active_threshold:
            active_emergencies.append({
                'id': e.id,
                'user_id': e.user_id,
                'reporter_name': user.full_name if user else 'Unknown',
                'lat': e.lat,
                'lng': e.lng,
                'extra_info': e.extra_info,
                'created_at': e.created_at.isoformat()
            })
    return jsonify({'emergencies': active_emergencies}), 200

@app.route('/api/emergency/<int:id>/info', methods=['PATCH'])
@login_required
def update_emergency_info(id):
    emergency = Emergency.query.get(id)
    if not emergency or emergency.user_id != current_user.id:
        return jsonify({'message': 'Unauthorized'}), 403
    
    data = request.json
    emergency.extra_info = data.get('extra_info', '')
    db.session.commit()
    return jsonify({'message': 'Info updated'}), 200

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

@app.route('/api/register', methods=['POST'])
def register():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    full_name = data.get('full_name')
    credential = data.get('credential', 'none')
    
    if User.query.filter_by(username=username).first():
        return jsonify({'message': 'Username already exists'}), 400
    
    hashed_password = generate_password_hash(password)
    role = 'volunteer' if credential != 'none' else 'civilian'
    
    new_user = User(
        username=username, 
        password=hashed_password, 
        full_name=full_name,
        role=role,
        credential=credential
    )
    db.session.add(new_user)
    db.session.commit()
    
    return jsonify({'message': 'Registered successfully'}), 201

@app.route('/api/login', methods=['POST'])
def login():
    data = request.json
    username = data.get('username')
    password = data.get('password')
    
    user = User.query.filter_by(username=username).first()
    
    if user and check_password_hash(user.password, password):
        login_user(user)
        return jsonify({
            'message': 'Logged in successfully',
            'user': {
                'id': user.id,
                'username': user.username,
                'full_name': user.full_name,
                'role': user.role,
                'credential': user.credential
            }
        }), 200
    
    return jsonify({'message': 'Invalid credentials'}), 401

@app.route('/api/logout', methods=['POST'])
@login_required
def logout():
    logout_user()
    return jsonify({'message': 'Logged out successfully'}), 200

@app.route('/api/me', methods=['GET'])
def get_me():
    if current_user.is_authenticated:
        # Check for active emergency for this user (as seeker)
        active_emergency = Emergency.query.filter_by(user_id=current_user.id, status='active').first()
        emergency_data = None
        if active_emergency:
            emergency_data = {
                'id': active_emergency.id,
                'lat': active_emergency.lat,
                'lng': active_emergency.lng,
                'extra_info': active_emergency.extra_info,
                'created_at': active_emergency.created_at.isoformat()
            }

        # Check for active mission (as responder)
        active_mission_resp = EmergencyResponse.query.filter_by(responder_id=current_user.id).filter(EmergencyResponse.status.in_(['responding', 'arrived'])).first()
        mission_data = None
        if active_mission_resp:
            emergency = Emergency.query.get(active_mission_resp.emergency_id)
            if emergency and emergency.status == 'active':
                reporter = User.query.get(emergency.user_id)
                mission_data = {
                    'emergency_id': emergency.id,
                    'lat': emergency.lat,
                    'lng': emergency.lng,
                    'extra_info': emergency.extra_info,
                    'reporter_name': reporter.full_name if reporter else 'Unknown',
                    'status': active_mission_resp.status
                }

        return jsonify({
            'user': {
                'id': current_user.id,
                'username': current_user.username,
                'full_name': current_user.full_name,
                'role': current_user.role,
                'credential': current_user.credential
            },
            'active_emergency': emergency_data,
            'active_mission': mission_data
        }), 200
    return jsonify({'user': None, 'active_emergency': None, 'active_mission': None}), 200

@app.route('/api/dev/reset', methods=['POST'])
def dev_reset_db():
    db.drop_all()
    db.create_all()
    return jsonify({'message': 'Database reset successfully'}), 200

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
