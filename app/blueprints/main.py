"""
Main blueprint - handles the index/landing page.
"""
from flask import Blueprint, render_template

main = Blueprint('main', __name__)


@main.route('/')
def index():
    """Landing page."""
    return render_template('index.html')


@main.route('/favicon.ico')
def favicon():
    """No icon; answer quietly instead of logging a 404 on every page load."""
    return '', 204
